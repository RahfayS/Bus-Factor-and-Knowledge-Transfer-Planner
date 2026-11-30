
from collections import defaultdict
from utils import connect_to_db

# python -m graph_construction.graph_centrality

def project_kg(driver, graph: str):
    """Create an undirected in-memory projection unless it exists."""
    records, _, _ = driver.execute_query(
        "RETURN gds.graph.exists($graph) AS graph_exists",
        graph=graph
    )

    if records[0]["graph_exists"]:
        return

    driver.execute_query("""
        CALL gds.graph.project(
            $graph,
            '*',
            {ALL: {type: '*', orientation: 'UNDIRECTED'}}
        )
    """,graph=graph)



def weighted_degree(driver, commit_weight: float = 5.0, pr_weight_open: float = 4.0,
                    pr_weight_close: float = 4.0, comment_weight: float = 2.0,
                    issue_comment_weight: float = 1.0, review_weight: float = 3.0):
    """
    Calculate component-specific developer contribution centrality.

    Contributions:
        Developer -COMMIT-> File <-HAS- Component
        Developer -OPENS-> PR -MODIFIES-> Component
        Developer -CLOSED-> PR -MODIFIES-> Component
        Developer -COMMENTS-> PR -MODIFIES-> Component
        Developer -REVIEW-> PR -MODIFIES-> Component
        Developer -ISSUE_COMMENT-> Issue <-REFERENCES- PR-MODIFIES-> Component

    Stores normalized scores as component-named Developer properties.

    Also recreates Developer-CONTRIBUTES_TO->Component edges.
    """


    query = """
    CALL () {
        // 1. Commit contributions
        MATCH (d:Developer)-[r:COMMIT]->(f:File)
              <-[:HAS]-(c:Component)

        WITH d, c, sum(coalesce(r.n_commits, 0)) AS n

        RETURN d, c,
               n AS commits,
               0 AS prs_open,
               0 AS prs_close,
               0 AS comments,
               0 AS issue_comments,
               0 AS reviews

        UNION ALL

        // 2. PRs opened
        MATCH (d:Developer)-[:OPENS]->(pr:PR)
              -[:MODIFIES]->(c:Component)

        WITH d, c, count(DISTINCT pr) AS n

        RETURN d, c,
               0 AS commits,
               n AS prs_open,
               0 AS prs_close,
               0 AS comments,
               0 AS issue_comments,
               0 AS reviews

        UNION ALL

        // 3. PRs closed
        MATCH (d:Developer)-[:CLOSED]->(pr:PR)
              -[:MODIFIES]->(c:Component)

        WITH d, c, count(DISTINCT pr) AS n

        RETURN d, c,
               0 AS commits,
               0 AS prs_open,
               n AS prs_close,
               0 AS comments,
               0 AS issue_comments,
               0 AS reviews

        UNION ALL

        // 4. PR comments
        MATCH (d:Developer)-[r:COMMENTS]->(pr:PR)
              -[:MODIFIES]->(c:Component)

        WITH DISTINCT d, c, r
        WITH d, c, sum(coalesce(r.n_comments, 0)) AS n

        RETURN d, c,
               0 AS commits,
               0 AS prs_open,
               0 AS prs_close,
               n AS comments,
               0 AS issue_comments,
               0 AS reviews

        UNION ALL

        // 5. Issue comments associated through PR references
        MATCH (d:Developer)-[r:ISSUE_COMMENT]->(i:Issue)
              <-[:REFERENCES]-(pr:PR)
              -[:MODIFIES]->(c:Component)

        // Prevent duplicate counts when multiple PRs
        // reference the same issue and component
        WITH DISTINCT d, c, r
        WITH d, c, sum(coalesce(r.n_comments, 0)) AS n

        RETURN d, c,
               0 AS commits,
               0 AS prs_open,
               0 AS prs_close,
               0 AS comments,
               n AS issue_comments,
               0 AS reviews
        UNION ALL

        // Each submitted review counts once in each component modified by its PR.
        MATCH (d:Developer)-[r:REVIEW]->(:PR)-[:MODIFIES]->(c:Component)
        WITH d, c, count(DISTINCT r) AS n
        RETURN d, c, 0 AS commits, 0 AS prs_open, 0 AS prs_close,
               0 AS comments, 0 AS issue_comments, n AS reviews
    }

    // Aggregate per developer-component pair
    WITH
        d, c,
        sum(commits) AS n_commits,
        sum(prs_open) AS n_prs_open,
        sum(prs_close) AS n_prs_close,
        sum(comments) AS n_comments,
        sum(issue_comments) AS n_issue_comments,
        sum(reviews) AS n_reviews
    WHERE c.reviews_collected = true

    // Calculate weighted contribution score
    WITH
        d, c,
        n_commits,
        n_prs_open,
        n_prs_close,
        n_comments,
        n_issue_comments,
        n_reviews,
        (
            n_commits * $commit_weight +
            n_prs_open * $pr_weight_open +
            n_prs_close * $pr_weight_close +
            n_comments * $comment_weight +
            n_issue_comments * $issue_comment_weight +
            n_reviews * $review_weight
        ) AS weighted_score

    // Total score for each component
    WITH
        c,
        collect({
            developer: d,
            commits: n_commits,
            prs: n_prs_open + n_prs_close,
            prs_open: n_prs_open,
            prs_close: n_prs_close,
            comments: n_comments,
            issue_comments: n_issue_comments,
            reviews: n_reviews,
            score: weighted_score
        }) AS contributions,
        sum(weighted_score) AS component_total

    UNWIND contributions AS entry

    RETURN
        elementId(entry.developer) AS developer_id,
        elementId(c) AS component_id,
        c.name AS component,
        entry.commits AS n_commits,
        entry.prs AS n_prs,
        entry.prs_open AS n_prs_open,
        entry.prs_close AS n_prs_close,
        entry.comments AS n_comments,
        entry.issue_comments AS n_issue_comments,
        entry.reviews AS n_reviews,
        entry.score AS weighted_score,
        CASE
            WHEN component_total > 0
            THEN toFloat(entry.score) / component_total
            ELSE 0.0
        END AS normalized_score

    ORDER BY component, weighted_score DESC
    """

    records, _, _ = driver.execute_query(
        query,
        commit_weight=commit_weight,
        pr_weight_open=pr_weight_open,
        pr_weight_close=pr_weight_close,
        comment_weight=comment_weight,
        issue_comment_weight=issue_comment_weight,
        review_weight=review_weight
    )

    developer_scores = defaultdict(list)
    relationship_scores = []

    for record in records:
        developer_id = record["developer_id"]
        component_id = record["component_id"]

        component_data = {
            "component_id": component_id,
            "component": record["component"],
            "weighted_score": record["weighted_score"],
            "normalized_score": record["normalized_score"],
            "n_commits": record["n_commits"],
            "n_prs": record["n_prs"],
            "n_prs_open": record["n_prs_open"],
            "n_prs_close": record["n_prs_close"],
            "n_comments": record["n_comments"],
            "n_issue_comments": record["n_issue_comments"],
            "n_reviews": record["n_reviews"]
        }

        developer_scores[developer_id].append(component_data)

        relationship_scores.append({
            "developer_id": developer_id,
            **component_data
        })

    # Store each component score as a separate Developer property
    def save_scores(tx):
        # Retrieve existing component names
        result = tx.run("""
            MATCH (c:Component)
            RETURN collect(DISTINCT c.name) AS names
        """)

        component_names = result.single()["names"]

        # Remove previous component-specific scores
        # without affecting existing developer properties
        tx.run("""
            MATCH (d:Developer)
            WITH d, $component_names AS names
            UNWIND names AS name
            SET d[name] = null
        """, component_names=component_names).consume()

        # Remove the previous JSON attribute
        tx.run("""
            MATCH (d:Developer)
            REMOVE d.component_centrality
        """).consume()

        # Delete old calculated relationships
        tx.run("""
            MATCH (:Developer)-[r:CONTRIBUTES_TO]->(:Component)
            DELETE r
        """).consume()

        # Update individual component attributes
        tx.run("""
            UNWIND $entries AS entry

            MATCH (d:Developer)
            WHERE elementId(d) = entry.developer_id

            MATCH (c:Component)
            WHERE elementId(c) = entry.component_id

            // Dynamic property name = component name
            SET d[c.name] = entry.normalized_score

            MERGE (d)-[r:CONTRIBUTES_TO]->(c)

            SET
                r.n_commits = entry.n_commits,
                r.n_prs = entry.n_prs,
                r.n_prs_open = entry.n_prs_open,
                r.n_prs_close = entry.n_prs_close,
                r.n_comments = entry.n_comments,
                r.n_issue_comments = entry.n_issue_comments,
                r.n_reviews = entry.n_reviews,
                r.weighted_score = entry.weighted_score,
                r.normalized_score = entry.normalized_score,
                r.weight = entry.weighted_score
        """, entries=relationship_scores).consume()
        tx.run("""
            MATCH (c:Component) WHERE c.reviews_collected = true
            SET c.reviews_scored = true,
                c.review_scored_repositories = coalesce(c.review_repositories, [])
        """).consume()

  
    with driver.session() as session:
        session.execute_write(save_scores)

    print(f"Updated {len(developer_scores)} developers")
    print(f"Calculated {len(relationship_scores)} component scores")

    return records




def construct_measures(graph: str):
    driver = connect_to_db()
    try:
        project_kg(driver, graph)
        weighted_degree(driver, commit_weight=5.0, pr_weight_open=4.0,
                        pr_weight_close=4.0, comment_weight=2.0)
    finally:
        driver.close()


if __name__ == "__main__":
    construct_measures(graph="knowledge_transfer")

from neo4j import GraphDatabase
from dotenv import load_dotenv
import os


# python -m graph_construction.build_graph

def connect_to_db():
    """
    Makes connection to Neo4J graph database
    """
    load_dotenv()

    # Get configuration values
    URI = os.getenv("NEO4J_URI")
    USERNAME = os.getenv("NEO4J_USERNAME")
    PASSWORD = os.getenv("NEO4J_PASSWORD")

    try:
        driver = GraphDatabase.driver(URI,auth=(USERNAME,PASSWORD))
        driver.verify_connectivity()
        print("Connection succeeded")
        return driver
    except Exception as e:
        print("Connection failed")
        raise e

def create_developer(driver,name:str,id:str,total_commits:int,total_prs_opened:int,total_pr_comments:int,files_touched:list[str]):
    query = """
    CREATE (d:Developer {
        name: $name,
        id: $id,
        total_commits: $total_commits,
        total_prs_opened: $total_prs_opened,
        total_pr_comments: $total_pr_comments,
        files_touched: $files_touched
    })
    RETURN d
    """

    records, summary, keys = driver.execute_query(
        query,
        name="Alice",
        id=1,
        database_="neo4j"
    )

    return records


def build_knowledge_graph(repo:str):







if __name__ == "__main__":
    connect_to_db()
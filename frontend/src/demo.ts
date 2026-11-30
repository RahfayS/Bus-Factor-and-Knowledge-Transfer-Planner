import {defaultWeights, type ComponentImpactData, type FileImpact, type ImpactContributor, type ContributionWeights, type AnalysisData, type GraphData, type GraphNode, type GraphEdge, type NodeType} from "./types";
// An explicitly labeled, reproducible sample for exploring the interface offline.
let seed = 173;
const random = () => {seed = (seed * 16807) % 2147483647; return (seed - 1) / 2147483646;};
const names = ["Observable core", "Subscription lifecycle", "Schedulers & concurrency", "Subject implementations", "Stream operators", "Error handling", "Testing utilities", "Backpressure", "Plugin integration"];
const people = ["Ben Christensen", "David Karnok", "Matt Jacobs", "George Campbell", "Artem Zinnatullin", "Graham Lea", "Daniel Lew", "Christopher Smith", "Paul Shamburek", "Nitesh Kant", "Aaron He", "Jake Wharton"];
const nodes: GraphNode[] = [], edges: GraphEdge[] = [];
function node(id: string, type: NodeType, label: string, properties: Record<string, unknown> = {}) {nodes.push({id, type, label, properties: {name: label, ...properties}});}
function edge(source: string, target: string, type: string, properties: Record<string, unknown> = {}) {edges.push({id: `e${edges.length}`, source, target, type, properties});}
names.forEach((name, i) => node(`c${i}`, "Component", name, {total_files: 18 + i * 4}));
people.forEach((name, i) => node(`d${i}`, "Developer", name, {total_commits: 42 + i * 73, total_prs_opened: 5 + i * 3}));
names.forEach((_, c) => {
  const count = 23 + Math.floor(random() * 28);
  for (let i = 0; i < count; i++) {
    const id = `f${c}-${i}`, file = ["Observable", "Operator", "Subscriber", "Scheduler", "Subject", "Subscription"][i % 6];
    node(id, "File", `src/main/java/rx/${file}${i || ""}.java`, {n_commits: 1 + Math.floor(random() * 110), n_contributors: 1 + Math.floor(random() * 8)});
    edge(`c${c}`, id, "HAS");
    edge(`d${Math.floor(random() * people.length)}`, id, "COMMIT", {n_commits: 1 + Math.floor(random() * 25)});
  }
  for (let i = 0; i < 9; i++) {
    const id = `p${c}-${i}`;
    node(id, "PR", ["Improve scheduler lifecycle", "Fix subscription cleanup", "Add operator coverage", "Handle concurrent emissions", "Refine stream error handling"][i % 5] + ` #${100 + c * 20 + i}`, {n_comments: 2 + i, n_commits: i + 1, additions: 18 * i + 7});
    edge(id, `c${c}`, "MODIFIES");
    edge(`d${Math.floor(random() * people.length)}`, id, "OPENS");
    edge(`d${Math.floor(random() * people.length)}`, id, "COMMENTS", {n_comments: i + 1});
    edge(`d${(c + i + 1) % people.length}`, id, "REVIEW", {review_id: 1000 + c * 20 + i, state: i % 3 === 0 ? "CHANGES_REQUESTED" : "APPROVED", body: "Illustrative review", submitted_at: "2015-08-20T12:00:00Z", commit_id: "illustrative"});
    if (i % 2 === 0) {
      node(`i${c}-${i}`, "Issue", `Investigate ${names[c].toLowerCase()} #${50 + c * 10 + i}`, {n_comments: i + 2});
      edge(id, `i${c}-${i}`, "REFERENCES");
    }
  }
  for (let d = 0; d < 4; d++) edge(`d${(c + d) % people.length}`, `c${c}`, "CONTRIBUTES_TO", {normalized_score: [.48, .29, .15, .08][d]});
});
export const demoGraph: GraphData = {nodes, edges};
export function demoAnalysis(p: number, weights: ContributionWeights = defaultWeights): AnalysisData {
  function score(shares: number[], offset = 0) {
    const entries = shares.map((share, i) => {
      // Illustrative activity mixes vary by contributor so each slider affects shares.
      const counts = [Math.round(share * 200), (i + offset) % 4 * 5,
        (i * 3 + offset) % 5 * 4, (i * 2 + offset + 1) % 6 * 3, (i * 7 + offset) % 8 * 9, (i * 5 + offset) % 7 * 12];
      const values = [weights.commit_weight, weights.pr_weight_open, weights.pr_weight_close, weights.review_weight, weights.comment_weight, weights.issue_weight];
      return {developer_id: `d${(i + offset) % people.length}`, name: people[(i + offset) % people.length], score: counts.reduce((sum, count, index) => sum + count * values[index], 0)};
    });
    const total = entries.reduce((sum, e) => sum + e.score, 0);
    const ranked = entries.filter(e => e.score > 0).map(e => ({developer_id: e.developer_id, name: e.name, weighted_score: e.score, contribution: e.score / total})).sort((a, b) => b.contribution - a.contribution);
    let sum = 0; const selected = [];
    for (const entry of ranked) {sum += entry.contribution; selected.push(entry); if (sum > p) break;}
    return {bus_factor: selected.length, developers: selected, contribution_loss: sum, contributors: ranked.length, all_developers: ranked, source: "Illustrative sample"};
  }
  return {repo: "Sample repository", p, weights: {...weights}, project: score([.24, .19, .15, .13, .10, .08, .06, .05]), components: names.map((name, i) => ({id: `c${i}`, name, files: nodes.filter(n => n.id.startsWith(`f${i}-`)).length, ...score(i % 3 === 0 ? [.68, .20, .12] : i % 3 === 1 ? [.39, .31, .18, .12] : [.24, .22, .19, .16, .11, .08], i)})), notes: []};
}

export function demoComponentImpact(componentId: string, p: number, weights: ContributionWeights): ComponentImpactData {
  const component = demoAnalysis(p, weights).components.find(c => c.id === componentId)!;
  const contributors: ImpactContributor[] = component.all_developers || [];
  const removed = component.developers as ImpactContributor[];
  const removedIds = new Set(removed.map(d => d.developer_id));
  const peopleIds = new Set(contributors.map(d => d.developer_id));
  const hasEdges = demoGraph.edges.filter(e => e.type === "HAS" && e.source === componentId);
  const fileIds = new Set(hasEdges.map(e => e.target));
  const commitEdges = demoGraph.edges.filter(e => e.type === "COMMIT" && fileIds.has(e.target) && peopleIds.has(e.source));
  const graphNodes = demoGraph.nodes.filter(n => n.id === componentId || fileIds.has(n.id) || peopleIds.has(n.id));
  const files: FileImpact[] = graphNodes.filter(n => n.type === "File").map(n => {
    const edges = commitEdges.filter(e => e.target === n.id), after = edges.filter(e => !removedIds.has(e.source));
    return {id:n.id, name:n.label, status: !edges.length ? "unmapped" : !after.length ? "uncovered" : after.length < edges.length ? "reduced" : "retained", before_authors:new Set(edges.map(e => e.source)).size, after_authors:new Set(after.map(e => e.source)).size, before_commits:edges.reduce((sum,e) => sum + Number(e.properties.n_commits || 0),0), after_commits:after.reduce((sum,e) => sum + Number(e.properties.n_commits || 0),0)};
  });
  const total = contributors.reduce((sum,d) => sum + d.weighted_score,0);
  const lost = removed.reduce((sum,d) => sum + d.weighted_score,0);
  return {component:{id:componentId,name:component.name}, repo:"Sample repository", p, weights, removed_ids:[...removedIds], removed_developers:removed, contributors:contributors.map(d => ({...d,removed:removedIds.has(d.developer_id)})), contribution_loss:component.contribution_loss,
    before:{weighted_score:total,contributors:contributors.length,covered_files:files.filter(f => f.before_authors > 0).length},
    after:{weighted_score:total-lost,contributors:contributors.length-removed.length,covered_files:files.filter(f => f.after_authors > 0).length},
    file_count:files.length,newly_uncovered:files.filter(f => f.status === "uncovered").length,reduced_files:files.filter(f => f.status === "reduced").length,unmapped_files:files.filter(f => f.status === "unmapped").length,files,
    graph:{nodes:graphNodes,edges:[...hasEdges,...commitEdges,...contributors.map(d => ({id:`impact:${d.developer_id}`,source:d.developer_id,target:componentId,type:"WEIGHTED_CONTRIBUTION",properties:{contribution:d.contribution}}))]}};
}

import {defaultWeights, type ContributionWeights, type AnalysisData, type GraphData, type GraphNode, type GraphEdge, type NodeType} from "./types";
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
        (i * 3 + offset) % 5 * 4, (i * 7 + offset) % 8 * 9, (i * 5 + offset) % 7 * 12];
      const values = [weights.commit_weight, weights.pr_weight_open, weights.pr_weight_close, weights.comment_weight, weights.issue_weight];
      return {name: people[(i + offset) % people.length], score: counts.reduce((sum, count, index) => sum + count * values[index], 0)};
    });
    const total = entries.reduce((sum, e) => sum + e.score, 0);
    const ranked = entries.filter(e => e.score > 0).map(e => ({name: e.name, contribution: e.score / total})).sort((a, b) => b.contribution - a.contribution);
    let sum = 0; const selected = [];
    for (const entry of ranked) {sum += entry.contribution; selected.push(entry); if (sum > p) break;}
    return {bus_factor: selected.length, developers: selected, contribution_loss: sum, contributors: ranked.length, source: "Illustrative sample"};
  }
  return {repo: "Sample repository", p, weights: {...weights}, project: score([.24, .19, .15, .13, .10, .08, .06, .05]), components: names.map((name, i) => ({id: `c${i}`, name, files: nodes.filter(n => n.id.startsWith(`f${i}-`)).length, ...score(i % 3 === 0 ? [.68, .20, .12] : i % 3 === 1 ? [.39, .31, .18, .12] : [.24, .22, .19, .16, .11, .08], i)})), notes: []};
}

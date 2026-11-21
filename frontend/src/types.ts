export type NodeType = "Component" | "Developer" | "File" | "PR" | "Issue";
export interface GraphNode { id: string; type: NodeType; label: string; properties: Record<string, unknown> }
export interface GraphEdge {id: string; source: string; target: string; type: string; properties: Record<string, unknown>}
export interface GraphData {nodes: GraphNode[]; edges: GraphEdge[]; truncated?: boolean; total_nodes?: number; rows?: Record<string, unknown>[]}
export interface Contributor {name?: string; email?: string; username?: string; contribution: number}
export interface Score {bus_factor: number; contribution_loss: number; contributors?: number; developers: Contributor[]; source?: string}
export interface ComponentScore extends Score {id: string; name: string; files?: number}
export interface ContributionWeights {commit_weight: number; pr_weight_open: number; pr_weight_close: number; comment_weight: number; issue_weight: number}
export const defaultWeights: ContributionWeights = {commit_weight: 5, pr_weight_open: 4, pr_weight_close: 4, comment_weight: 2, issue_weight: 1};
export const weightControls: {key: keyof ContributionWeights; label: string}[] = [
  {key: "commit_weight", label: "Commits"}, {key: "pr_weight_open", label: "PRs opened"},
  {key: "pr_weight_close", label: "PRs closed"}, {key: "comment_weight", label: "PR comments"},
  {key: "issue_weight", label: "Issue comments"},
];
export interface AnalysisData {weights: ContributionWeights; repo: string; p: number; project: Score | null; components: ComponentScore[]; notes: string[]}
export const colors: Record<NodeType, string> = {Component: "#d7ad64", Developer: "#b49be9", File: "#6db6ae", PR: "#e48e9c", Issue: "#7d9ed6"};
export const nodeTypes = Object.keys(colors) as NodeType[];
export async function request<T>(path: string, options?: RequestInit): Promise<T> {
  const response = await fetch(`/api/${path}`, options);
  if (!response.ok) {let message = "The local API is unavailable. Start the Python API and retry."; try {message = (await response.json()).error || message;} catch { /* Non-JSON proxy errors. */ } throw new Error(message);}
  return response.json();
}

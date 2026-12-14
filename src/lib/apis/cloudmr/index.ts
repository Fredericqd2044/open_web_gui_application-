/** Same-origin Brain adapter API. `token` is Open WebUI's token, never a Brain JWT.
 * Do not persist passwords or approvalRef in chat/workflow state.
 * Structured AgentResponse is deliberately preserved instead of OpenAI conversion.
 */
export type CloudMRApp = 'camrie' | 'mroptimum';
export interface BrainPageContext {
    appId: CloudMRApp | 'central';
    page: 'setup' | 'jobs' | 'results' | 'admin';
    setup: Record<string, unknown>;
    setupRevision?: number | null;
    selectedFileIds?: string[];
    computingUnitId?: string | null;
    jobId?: string | null;
    /** Backend-issued repair ID, NOT the frontend workflowInstanceId. */
    workflowId?: string | null;
    correctionProposalId?: string | null;
    resubmissionPlanId?: string | null;
    resubmissionSourceJobId?: string | null;
}
export interface BrainResponse {
    message: string;
    status: 'complete' | 'needs_user_input' | 'failed';
    citations: { source: string; locator: string }[];
    actions: { type: string; payload: Record<string, unknown> }[];
    data: Record<string, unknown>;
    toolCalls: { name: string; status: string; error?: string | null }[];
    traceId: string;
}
export type ApprovalAction = 'submit_camrie_simulation' | 'submit_mroptimum_job'
    | 'apply_setup_correction' | 'resubmit_job';

async function request<T>(token: string, path: string, method = 'GET', body?: unknown): Promise<T> {
    const response = await fetch('/api/v1/cloudmr' + path, {
        method,
        headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' },
        credentials: 'same-origin',
        ...(body === undefined ? {} : { body: JSON.stringify(body) })
    });
    const result = await response.json();
    if (!response.ok) {
        // Never log request bodies, credentials or upstream response dumps.
        const code = result?.detail?.code ?? `cloudmr_http_${response.status}`;
        throw new Error(code);
    }
    return result as T;
}
export const getBrainConnection = (token: string) =>
    request<{ configured: boolean; linked: boolean; expiresAt?: number }>(token, '/connection');
export const linkBrainAccount = (token: string, email: string, password: string) =>
    request<{ linked: boolean; expiresAt: number }>(token, '/connection', 'POST', { email, password });
export const unlinkBrainAccount = (token: string) =>
    request<{ linked: boolean }>(token, '/connection', 'DELETE');
export const chatWithBrain = (token: string, body: {
    message: string; sessionId: string; context: BrainPageContext; approvalRef?: string;
}) => request<BrainResponse>(token, '/chat', 'POST', body);
/** Call only after the user explicitly approves the displayed exact setup. */
export const approveBrainAction = (token: string, body: {
    action: ApprovalAction; sessionId: string; context: BrainPageContext;
    setup: Record<string, unknown>;
}) => request<{ approvalRef: string; action: ApprovalAction; expiresAt: number }>(token, '/approvals', 'POST', body);
export const getBrainFiles = (token: string, app: CloudMRApp) =>
    request<{ files: { id: string; filename: string; size?: number; format?: string }[] }>(token, '/files?app=' + app);
export const getBrainComputingUnits = (token: string, app: CloudMRApp) =>
    request<{ computingUnits: { computingUnitId: string; alias: string; mode: string; status: string }[] }>(token, '/computing-units?app=' + app);
export const getBrainJobs = (token: string) => request<Record<string, unknown>>(token, '/jobs');
export const getBrainJob = (token: string, id: string) => {
    if (!/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(id))
        throw new Error('invalid_job_id');
    return request<Record<string, unknown>>(token, '/jobs/' + encodeURIComponent(id));
};

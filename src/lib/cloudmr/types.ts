/**
 * CloudMR workflow state (Phase 1: structure only).
 *
 * These are LOCAL frontend fields, stored on the Open WebUI chat record under
 * the `cloudmr` key. They are display state, not authority: CloudMR Brain and
 * the CloudMR API remain the source of truth for job status, ownership and
 * approval validity.
 *
 * Never put credentials here: no passwords, Cognito tokens, approval
 * signatures (`submissionApproval`) or presigned download URLs. The persistence
 * layer only keeps the fields declared below (see persistence.ts).
 */

export const WORKFLOW_STATE_VERSION = 1;

export type WorkflowType = 'camrie' | 'mroptimum' | 'sequential';

/** Brain's `context.appId` values (contracts.py PageContext). */
export type CloudMRAppId = 'camrie' | 'mroptimum' | 'central';

/** Lifecycle steps shared by every stage. `handoff` is sequential stage 2 only. */
export type LifecycleStep =
	| 'inputs'
	| 'configuration'
	| 'validation'
	| 'approval'
	| 'submission'
	| 'monitoring'
	| 'results'
	| 'handoff';

export type ValidationStatus = 'not_started' | 'pending' | 'passed' | 'failed' | 'unknown';

/** Mirrors what the backend reports; the frontend never decides an approval. */
export type ApprovalStatus = 'not_requested' | 'requested' | 'granted' | 'expired' | 'rejected';

export type ExecutionStatus =
	| 'not_submitted'
	| 'queued'
	| 'running'
	| 'completed'
	| 'failed'
	| 'unknown';

export interface StageState {
	/** Which CloudMR application this stage runs in (maps to context.appId). */
	appId: Exclude<CloudMRAppId, 'central'>;
	step: LifecycleStep;
	/** CloudMR file IDs (context.selectedFileIds). Not Open WebUI upload IDs. */
	inputFileIds: string[];
	/** Draft setup shown to the user (context.setup). */
	configuration: Record<string, unknown>;
	/** Brain's setupRevision, when one is known. */
	configurationRevision: number | null;
	validation: { status: ValidationStatus; messages: string[] };
	approval: { status: ApprovalStatus };
	/** CloudMR pipeline job UUIDs (context.jobId). */
	jobIds: string[];
	/** Last status the backend reported; always shown as "last known". */
	execution: { lastKnownStatus: ExecutionStatus; observedAt: number | null };
	/** Result references only. A download link is fetched on demand, never stored. */
	results: { jobId: string; kind: string }[];
	error: { code: string; message: string } | null;
}

export interface WorkflowState {
	version: typeof WORKFLOW_STATE_VERSION;
	workflowType: WorkflowType;
	/** Client-generated UUID; for the sequential workflow it becomes Brain's context.workflowId. */
	workflowInstanceId: string;
	/** Binding: state is ignored unless both match the viewer and the chat. */
	ownerUserId: string;
	chatId: string;
	current: { stage: number };
	stages: StageState[];
	updatedAt: number;
}

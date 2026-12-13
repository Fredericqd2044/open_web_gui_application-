/**
 * Creating, sanitising and binding CloudMR workflow state.
 *
 * Pure functions (no stores, no network) so they can be unit-tested.
 *
 * Isolation rules
 *  * A state is accepted only if its `ownerUserId` is the signed-in user and its
 *    `chatId` is the chat being viewed. Copies made by cloning, importing or
 *    sharing a chat carry another chat's binding and are discarded.
 *  * Only declared fields survive `sanitizeWorkflowState`; anything that looks
 *    like a credential, approval signature or presigned URL is dropped.
 */
import { v4 as uuidv4 } from 'uuid';

import { MODULES, isWorkflowType } from './modules';
import {
	WORKFLOW_STATE_VERSION,
	type ApprovalStatus,
	type ExecutionStatus,
	type LifecycleStep,
	type StageState,
	type ValidationStatus,
	type WorkflowState,
	type WorkflowType
} from './types';

/** Top-level key on the Open WebUI chat record. */
export const CHAT_STATE_KEY = 'cloudmr';

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const ID_RE = /^[A-Za-z0-9._:-]{1,128}$/;
const MAX_IDS = 100;
const MAX_MESSAGES = 20;
const MAX_TEXT = 500;
const MAX_CONFIG_DEPTH = 4;
const MAX_CONFIG_KEYS = 100;

const STEPS: LifecycleStep[] = [
	'inputs',
	'configuration',
	'validation',
	'approval',
	'submission',
	'monitoring',
	'results',
	'handoff'
];
const VALIDATION: ValidationStatus[] = ['not_started', 'pending', 'passed', 'failed', 'unknown'];
const APPROVAL: ApprovalStatus[] = ['not_requested', 'requested', 'granted', 'expired', 'rejected'];
const EXECUTION: ExecutionStatus[] = [
	'not_submitted',
	'queued',
	'running',
	'completed',
	'failed',
	'unknown'
];

// Keys and values that must never be persisted in workflow state.
const SENSITIVE_KEY_RE =
	/(pass(word)?|secret|token|credential|signature|approval|authori[sz]ation|cookie|url|href|link|presign)/i;
const JWT_RE = /eyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\./;
const URL_RE = /^[a-z][a-z0-9+.-]*:\/\//i;

const isObject = (v: unknown): v is Record<string, unknown> =>
	typeof v === 'object' && v !== null && !Array.isArray(v);

const oneOf = <T extends string>(allowed: readonly T[], v: unknown, fallback: T): T =>
	typeof v === 'string' && (allowed as readonly string[]).includes(v) ? (v as T) : fallback;

const text = (v: unknown): string => (typeof v === 'string' ? v.slice(0, MAX_TEXT) : '');

const safeString = (v: string) => !JWT_RE.test(v) && !URL_RE.test(v.trim());

const ids = (v: unknown, re = ID_RE): string[] =>
	Array.isArray(v)
		? v.filter((x): x is string => typeof x === 'string' && re.test(x)).slice(0, MAX_IDS)
		: [];

/** Plain JSON configuration, bounded, with sensitive keys and values removed. */
export const sanitizeConfiguration = (v: unknown, depth = 0): Record<string, unknown> => {
	if (!isObject(v) || depth > MAX_CONFIG_DEPTH) return {};
	const out: Record<string, unknown> = {};
	for (const [key, value] of Object.entries(v).slice(0, MAX_CONFIG_KEYS)) {
		if (SENSITIVE_KEY_RE.test(key)) continue;
		const clean = sanitizeValue(value, depth + 1);
		if (clean !== undefined) out[key] = clean;
	}
	return out;
};

const sanitizeValue = (v: unknown, depth: number): unknown => {
	if (v === null || typeof v === 'boolean') return v;
	if (typeof v === 'number') return Number.isFinite(v) ? v : undefined;
	if (typeof v === 'string') return safeString(v) ? v.slice(0, MAX_TEXT) : undefined;
	if (Array.isArray(v) && depth <= MAX_CONFIG_DEPTH)
		return v
			.slice(0, MAX_CONFIG_KEYS)
			.map((x) => sanitizeValue(x, depth + 1))
			.filter((x) => x !== undefined);
	if (isObject(v)) return sanitizeConfiguration(v, depth);
	return undefined;
};

export const emptyStage = (appId: StageState['appId'], step: LifecycleStep): StageState => ({
	appId,
	step,
	inputFileIds: [],
	configuration: {},
	configurationRevision: null,
	validation: { status: 'not_started', messages: [] },
	approval: { status: 'not_requested' },
	jobIds: [],
	execution: { lastKnownStatus: 'not_submitted', observedAt: null },
	results: [],
	error: null
});

/** A fresh, unbound state for a new chat (chatId is set once the chat exists). */
export const createWorkflowState = (
	workflowType: WorkflowType,
	ownerUserId: string,
	now: number = Date.now()
): WorkflowState => ({
	version: WORKFLOW_STATE_VERSION,
	workflowType,
	workflowInstanceId: uuidv4(),
	ownerUserId,
	chatId: '',
	current: { stage: 0 },
	stages: MODULES[workflowType].stages.map((s) => emptyStage(s.appId, s.steps[0].id)),
	updatedAt: now
});

export const bindWorkflowState = (
	state: WorkflowState,
	chatId: string,
	now: number = Date.now()
): WorkflowState => {
	if (state.chatId && state.chatId !== chatId) {
		throw new Error('Workflow state already belongs to another chat');
	}
	return { ...state, chatId, updatedAt: now };
};

const sanitizeStage = (raw: unknown, expectedAppId: StageState['appId']): StageState => {
	const s = isObject(raw) ? raw : {};
	const validation = isObject(s.validation) ? s.validation : {};
	const approval = isObject(s.approval) ? s.approval : {};
	const execution = isObject(s.execution) ? s.execution : {};
	const error = isObject(s.error) ? s.error : null;
	const revision = s.configurationRevision;
	return {
		appId: expectedAppId, // from the module definition, never from stored data
		step: oneOf(STEPS, s.step, 'inputs'),
		inputFileIds: ids(s.inputFileIds),
		configuration: sanitizeConfiguration(s.configuration),
		configurationRevision:
			typeof revision === 'number' && Number.isInteger(revision) && revision >= 0 ? revision : null,
		validation: {
			status: oneOf(VALIDATION, validation.status, 'unknown'),
			messages: (Array.isArray(validation.messages) ? validation.messages : [])
				.map(text)
				.filter((m) => m && safeString(m))
				.slice(0, MAX_MESSAGES)
		},
		approval: { status: oneOf(APPROVAL, approval.status, 'not_requested') },
		jobIds: ids(s.jobIds, UUID_RE).map((id) => id.toLowerCase()),
		execution: {
			lastKnownStatus: oneOf(EXECUTION, execution.lastKnownStatus, 'unknown'),
			observedAt:
				typeof execution.observedAt === 'number' && Number.isFinite(execution.observedAt)
					? execution.observedAt
					: null
		},
		results: (Array.isArray(s.results) ? s.results : [])
			.filter(isObject)
			.filter((r) => typeof r.jobId === 'string' && UUID_RE.test(r.jobId))
			.filter((r) => typeof r.kind === 'string' && ID_RE.test(r.kind))
			.map((r) => ({ jobId: (r.jobId as string).toLowerCase(), kind: r.kind as string }))
			.slice(0, MAX_IDS),
		error:
			error && typeof error.code === 'string' && ID_RE.test(error.code)
				? { code: error.code, message: safeString(text(error.message)) ? text(error.message) : '' }
				: null
	};
};

/** Rebuild a state from untrusted stored data. Returns null if it is not usable. */
export const sanitizeWorkflowState = (raw: unknown): WorkflowState | null => {
	if (!isObject(raw) || raw.version !== WORKFLOW_STATE_VERSION) return null;
	if (!isWorkflowType(raw.workflowType)) return null;
	if (typeof raw.workflowInstanceId !== 'string' || !UUID_RE.test(raw.workflowInstanceId))
		return null;
	if (typeof raw.ownerUserId !== 'string' || !ID_RE.test(raw.ownerUserId)) return null;
	if (typeof raw.chatId !== 'string' || !ID_RE.test(raw.chatId)) return null;

	const definition = MODULES[raw.workflowType];
	const storedStages = Array.isArray(raw.stages) ? raw.stages : [];
	const stages = definition.stages.map((d, i) => sanitizeStage(storedStages[i], d.appId));
	const stageIndex = isObject(raw.current) ? raw.current.stage : 0;
	return {
		version: WORKFLOW_STATE_VERSION,
		workflowType: raw.workflowType,
		workflowInstanceId: raw.workflowInstanceId.toLowerCase(),
		ownerUserId: raw.ownerUserId,
		chatId: raw.chatId,
		current: {
			stage:
				typeof stageIndex === 'number' &&
				Number.isInteger(stageIndex) &&
				stageIndex >= 0 &&
				stageIndex < stages.length
					? stageIndex
					: 0
		},
		stages,
		updatedAt:
			typeof raw.updatedAt === 'number' && Number.isFinite(raw.updatedAt) ? raw.updatedAt : 0
	};
};

/**
 * The state stored on a chat record, if it belongs to this viewer and this
 * chat. Anything else (another user's state, a copied chat's state, malformed
 * data) is treated as "no workflow".
 */
export const acceptStoredState = (
	raw: unknown,
	viewerUserId: string | undefined,
	chatId: string
): WorkflowState | null => {
	const state = sanitizeWorkflowState(raw);
	if (!state || !viewerUserId) return null;
	if (state.ownerUserId !== viewerUserId || state.chatId !== chatId) return null;
	return state;
};

/** The value written to the chat record (sanitised again on the way out). */
export const serializeWorkflowState = (state: WorkflowState): WorkflowState => {
	const clean = sanitizeWorkflowState(state);
	if (!clean) throw new Error('Refusing to persist an invalid workflow state');
	return clean;
};

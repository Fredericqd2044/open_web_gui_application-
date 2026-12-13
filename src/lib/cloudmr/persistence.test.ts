import { describe, expect, it } from 'vitest';

import { MODULES } from './modules';
import {
	acceptStoredState,
	bindWorkflowState,
	createWorkflowState,
	sanitizeConfiguration,
	sanitizeWorkflowState,
	serializeWorkflowState
} from './persistence';

const ALICE = '11111111-aaaa-4aaa-8aaa-aaaaaaaaaaaa';
const BOB = '22222222-bbbb-4bbb-8bbb-bbbbbbbbbbbb';
const CHAT_1 = '33333333-cccc-4ccc-8ccc-cccccccccccc';
const CHAT_2 = '44444444-dddd-4ddd-8ddd-dddddddddddd';
const JOB = '55555555-eeee-4eee-8eee-eeeeeeeeeeee';

const bound = (
	type: 'camrie' | 'mroptimum' | 'sequential' = 'camrie',
	user = ALICE,
	chat = CHAT_1
) => bindWorkflowState(createWorkflowState(type, user, 1000), chat, 2000);

describe('module structure', () => {
	it('single modules have one seven-step stage', () => {
		for (const id of ['camrie', 'mroptimum'] as const) {
			expect(MODULES[id].stages).toHaveLength(1);
			expect(MODULES[id].stages[0].steps.map((s) => s.id)).toEqual([
				'inputs',
				'configuration',
				'validation',
				'approval',
				'submission',
				'monitoring',
				'results'
			]);
		}
	});

	it('sequential workflow composes CAMRIE, handoff, MR Optimum, final results', () => {
		const stages = MODULES.sequential.stages;
		expect(stages.map((s) => s.appId)).toEqual(['camrie', 'camrie', 'mroptimum', 'mroptimum']);
		expect(stages[1].steps.map((s) => s.id)).toEqual(['results', 'handoff']);
		expect(stages[3].steps.map((s) => s.id)).toEqual(['results']);
	});
});

describe('creating and binding', () => {
	it('new state is unbound, fresh and per module', () => {
		const a = createWorkflowState('sequential', ALICE);
		const b = createWorkflowState('sequential', ALICE);
		expect(a.chatId).toBe('');
		expect(a.workflowInstanceId).not.toBe(b.workflowInstanceId);
		expect(a.stages).toHaveLength(4);
		expect(
			a.stages.every((s) => s.jobIds.length === 0 && s.approval.status === 'not_requested')
		).toBe(true);
	});

	it('a state can never be re-bound to another chat', () => {
		expect(() => bindWorkflowState(bound(), CHAT_2)).toThrow();
	});

	it('unbound state is never persisted', () => {
		expect(() => serializeWorkflowState(createWorkflowState('camrie', ALICE))).toThrow();
	});
});

describe('isolation', () => {
	it('accepts state only for its own user and chat', () => {
		const stored = serializeWorkflowState(bound());
		expect(acceptStoredState(stored, ALICE, CHAT_1)?.chatId).toBe(CHAT_1);
		expect(acceptStoredState(stored, BOB, CHAT_1)).toBeNull(); // another user (shared chat)
		expect(acceptStoredState(stored, ALICE, CHAT_2)).toBeNull(); // cloned or imported chat
		expect(acceptStoredState(stored, undefined, CHAT_1)).toBeNull(); // signed out
	});

	it('a cloned chat does not inherit job IDs or approvals', () => {
		const original = bound();
		original.stages[0].jobIds = [JOB];
		original.stages[0].approval = { status: 'granted' };
		const copiedRecord = JSON.parse(JSON.stringify(serializeWorkflowState(original)));
		expect(acceptStoredState(copiedRecord, ALICE, CHAT_2)).toBeNull();
	});

	it('rejects malformed or foreign data', () => {
		for (const raw of [
			null,
			'x',
			[],
			{},
			{ ...bound(), version: 2 },
			{ ...bound(), workflowType: 'evil' }
		]) {
			expect(sanitizeWorkflowState(raw)).toBeNull();
		}
		expect(sanitizeWorkflowState({ ...bound(), workflowInstanceId: 'not-a-uuid' })).toBeNull();
	});
});

describe('no secrets in workflow state', () => {
	it('drops credential-like keys and values from configuration', () => {
		const clean = sanitizeConfiguration({
			resolution: 2,
			coil: { name: 'birdcage', password: 'p' },
			idToken: 'eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ4In0.sig',
			note: 'eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ4In0.sig',
			submissionApproval: { signature: 'a'.repeat(64) },
			downloadUrl: 'https://bucket.s3.amazonaws.com/x?X-Amz-Signature=abc',
			source: 'https://bucket.s3.amazonaws.com/x?X-Amz-Signature=abc',
			refresh_token: 'r',
			nested: { deeper: { authorization: 'Bearer x', ok: true } }
		});
		expect(clean).toEqual({
			resolution: 2,
			coil: { name: 'birdcage' },
			nested: { deeper: { ok: true } }
		});
	});

	it('keeps only declared fields when loading stored state', () => {
		const raw: any = serializeWorkflowState(bound('mroptimum'));
		raw.cognitoToken = 'eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ4In0.sig';
		raw.stages[0].submissionApproval = { signature: 'a'.repeat(64) };
		raw.stages[0].results = [{ jobId: JOB, kind: 'snr', url: 'https://x/presigned' }];
		raw.stages[0].appId = 'camrie'; // stage app comes from the module, not storage
		raw.stages[0].jobIds = [JOB, 'not-a-uuid'];
		const state = sanitizeWorkflowState(raw)!;
		const text = JSON.stringify(state);
		expect(text).not.toContain('eyJ');
		expect(text).not.toContain('signature');
		expect(text).not.toContain('presigned');
		expect(state.stages[0].appId).toBe('mroptimum');
		expect(state.stages[0].results).toEqual([{ jobId: JOB, kind: 'snr' }]);
		expect(state.stages[0].jobIds).toEqual([JOB]);
	});

	it('stage count always follows the module definition', () => {
		const raw: any = serializeWorkflowState(bound('sequential'));
		raw.stages = raw.stages.slice(0, 1);
		raw.current.stage = 9;
		const state = sanitizeWorkflowState(raw)!;
		expect(state.stages).toHaveLength(4);
		expect(state.current.stage).toBe(0);
	});
});

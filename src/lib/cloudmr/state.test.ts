import { beforeEach, describe, expect, it, vi } from 'vitest';
import { get } from 'svelte/store';

import {
	CHAT_STATE_KEY,
	bindWorkflowState,
	createWorkflowState,
	serializeWorkflowState
} from './persistence';
import {
	bindCreatedChat,
	currentWorkflow,
	initNewChat,
	resetWorkflowState,
	syncChat,
	workflowPersistError,
	workflowState
} from './state';

const ALICE = '11111111-aaaa-4aaa-8aaa-aaaaaaaaaaaa';
const BOB = '22222222-bbbb-4bbb-8bbb-bbbbbbbbbbbb';
const CHAT_1 = '33333333-cccc-4ccc-8ccc-cccccccccccc';
const CHAT_2 = '44444444-dddd-4ddd-8ddd-dddddddddddd';

const record = (state: any) => ({ chat: { title: 't', [CHAT_STATE_KEY]: state } });
const stored = (type: any, user: string, chat: string) =>
	serializeWorkflowState(bindWorkflowState(createWorkflowState(type, user), chat));

beforeEach(() => resetWorkflowState());

describe('new chats', () => {
	it('?workflow= creates an unbound draft; anything else means no workflow', () => {
		initNewChat('camrie', ALICE);
		expect(get(workflowState)?.workflowType).toBe('camrie');
		expect(get(workflowState)?.chatId).toBe('');
		for (const value of [null, '', 'CAMRIE', 'central', '__proto__', 'toString']) {
			initNewChat(value, ALICE);
			expect(get(workflowState)).toBeNull();
		}
		initNewChat('camrie', undefined);
		expect(get(workflowState)).toBeNull();
	});

	it('every new chat gets a fresh workflow instance', () => {
		initNewChat('sequential', ALICE);
		const first = get(workflowState)!.workflowInstanceId;
		initNewChat('sequential', ALICE);
		expect(get(workflowState)!.workflowInstanceId).not.toBe(first);
	});
});

describe('binding a created chat', () => {
	it('binds before the chat id is published and stores the state on the chat', async () => {
		initNewChat('mroptimum', ALICE);
		const persist = vi.fn().mockResolvedValue({});
		const pending = bindCreatedChat(CHAT_1, ALICE, 'tok', persist);
		// Synchronously bound: a chat-id change now must not discard it.
		expect(get(workflowState)?.chatId).toBe(CHAT_1);
		const fetchChat = vi.fn();
		await syncChat(CHAT_1, ALICE, 'tok', fetchChat);
		await pending;
		expect(fetchChat).not.toHaveBeenCalled();
		expect(get(workflowState)?.workflowType).toBe('mroptimum');
		expect(persist).toHaveBeenCalledTimes(1);
		const [, id, patch] = persist.mock.calls[0];
		expect(id).toBe(CHAT_1);
		expect(Object.keys(patch)).toEqual([CHAT_STATE_KEY]); // nothing else on the chat is touched
		expect(patch[CHAT_STATE_KEY].ownerUserId).toBe(ALICE);
	});

	it('no draft, wrong user or a temporary chat id: nothing is stored', async () => {
		const persist = vi.fn().mockResolvedValue({});
		await bindCreatedChat(CHAT_1, ALICE, 'tok', persist); // no draft
		initNewChat('camrie', ALICE);
		await bindCreatedChat(CHAT_1, BOB, 'tok', persist);
		await bindCreatedChat('temporary:abc:123', ALICE, 'tok', persist);
		expect(persist).not.toHaveBeenCalled();
	});

	it('a failed save is reported, not hidden', async () => {
		initNewChat('camrie', ALICE);
		await bindCreatedChat(CHAT_1, ALICE, 'tok', vi.fn().mockRejectedValue(new Error('x')));
		expect(get(workflowPersistError)).toBeTruthy();
	});
});

describe('switching chats', () => {
	it('loads the state stored on the chat being viewed', async () => {
		await syncChat(CHAT_1, ALICE, 'tok', async () => record(stored('sequential', ALICE, CHAT_1)));
		expect(get(currentWorkflow)?.module.id).toBe('sequential');
		expect(get(currentWorkflow)?.stage.id).toBe('camrie-run');
	});

	it("never shows another chat's or another user's state", async () => {
		await syncChat(CHAT_2, ALICE, 'tok', async () => record(stored('camrie', ALICE, CHAT_1)));
		expect(get(workflowState)).toBeNull(); // copied from another chat
		await syncChat(CHAT_1, BOB, 'tok', async () => record(stored('camrie', ALICE, CHAT_1)));
		expect(get(workflowState)).toBeNull(); // another user's chat
	});

	it('clears the previous chat immediately and ignores late responses', async () => {
		await syncChat(CHAT_1, ALICE, 'tok', async () => record(stored('camrie', ALICE, CHAT_1)));
		let release!: (v: any) => void;
		const slow = syncChat(CHAT_2, ALICE, 'tok', () => new Promise((r) => (release = r)));
		expect(get(workflowState)).toBeNull(); // CHAT_1 state gone while CHAT_2 loads
		initNewChat(null, ALICE); // user moves on before CHAT_2 answers
		release(record(stored('mroptimum', ALICE, CHAT_2)));
		await slow;
		expect(get(workflowState)).toBeNull();
	});

	it('a draft survives the switch to the new (unsaved) chat id', async () => {
		initNewChat('camrie', ALICE);
		await syncChat('', ALICE, 'tok', vi.fn());
		expect(get(workflowState)?.workflowType).toBe('camrie');
	});

	it('signing out or changing user clears the state', async () => {
		await syncChat(CHAT_1, ALICE, 'tok', async () => record(stored('camrie', ALICE, CHAT_1)));
		await syncChat(CHAT_1, undefined, 'tok', vi.fn());
		expect(get(workflowState)).toBeNull();
	});

	it('temporary and channel chats never load workflow state', async () => {
		const fetchChat = vi.fn();
		await syncChat('temporary:s:1', ALICE, 'tok', fetchChat);
		await syncChat('channel:x', ALICE, 'tok', fetchChat);
		expect(fetchChat).not.toHaveBeenCalled();
	});
});

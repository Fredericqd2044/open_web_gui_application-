/**
 * Workflow state of the MAIN chat (side chats in tabs never carry a workflow).
 *
 * Lifecycle
 *   initNewChat(?workflow=)  -> unbound draft (chatId '') or no workflow
 *   bindCreatedChat(id)      -> draft bound to the chat Open WebUI just created,
 *                               then stored on that chat record
 *   syncChat(chatId, user)   -> state of the chat now on screen, loaded from its
 *                               record; anything not bound to (user, chat) is dropped
 *
 * Phase 1 sends nothing to CloudMR: there is no Brain call, job submission or
 * CloudMR API request anywhere in this module.
 */
import { derived, get, writable } from 'svelte/store';

import { getChatById, updateChatById } from '$lib/apis/chats';
import { isSavedChatId } from '$lib/utils/chatId';

import { MODULES, isWorkflowType } from './modules';
import {
	CHAT_STATE_KEY,
	acceptStoredState,
	bindWorkflowState,
	createWorkflowState,
	serializeWorkflowState
} from './persistence';
import type { WorkflowState } from './types';

type FetchChat = (token: string, id: string) => Promise<any>;
type PersistChat = (token: string, id: string, patch: object) => Promise<any>;

export const workflowState = writable<WorkflowState | null>(null);
/** Whether the experiment panel is open (UI only, not persisted). */
export const experimentPanelOpen = writable(true);
/** Set when storing the workflow on the chat failed; shown in the workspace. */
export const workflowPersistError = writable<string | null>(null);

/**
 * Read-only view for consumers such as the future diagnostic assistant. They
 * must not keep their own copy of experiment state.
 */
export const currentWorkflow = derived(workflowState, ($s) =>
	$s
		? {
				state: $s,
				module: MODULES[$s.workflowType],
				stage: MODULES[$s.workflowType].stages[$s.current.stage]
			}
		: null
);

// Incremented on every chat/user switch; late responses for an older chat are ignored.
let generation = 0;

export const initNewChat = (
	workflowParam: string | null | undefined,
	userId: string | undefined
) => {
	generation++;
	workflowPersistError.set(null);
	workflowState.set(
		userId && isWorkflowType(workflowParam) ? createWorkflowState(workflowParam, userId) : null
	);
};

/**
 * Bind the unsaved draft to the chat Open WebUI just created. The state is
 * updated synchronously, before the caller publishes the new chat id, so
 * syncChat sees it as already bound and never discards it.
 */
export const bindCreatedChat = async (
	chatId: string,
	userId: string | undefined,
	token: string,
	persist: PersistChat = updateChatById
): Promise<void> => {
	const draft = get(workflowState);
	if (!draft || draft.chatId || !userId || draft.ownerUserId !== userId) return;
	if (!isSavedChatId(chatId)) return;
	const bound = bindWorkflowState(draft, chatId);
	workflowState.set(bound);
	try {
		await persist(token, chatId, { [CHAT_STATE_KEY]: serializeWorkflowState(bound) });
	} catch {
		workflowPersistError.set('The workflow could not be saved with this conversation.');
	}
};

/** Follow the chat on screen. Never shows one chat's state on another. */
export const syncChat = async (
	chatId: string,
	userId: string | undefined,
	token: string,
	fetchChat: FetchChat = getChatById
): Promise<void> => {
	const current = get(workflowState);
	if (current && userId && current.ownerUserId === userId && current.chatId === chatId) return;

	const mine = ++generation;
	workflowPersistError.set(null);
	workflowState.set(null);
	if (!userId || !isSavedChatId(chatId)) return;

	const chat = await fetchChat(token, chatId).catch(() => null);
	if (mine !== generation) return; // the user moved on, or another chat loaded
	workflowState.set(acceptStoredState(chat?.chat?.[CHAT_STATE_KEY], userId, chatId));
};

/** Forget everything (sign-out or user change). */
export const resetWorkflowState = () => {
	generation++;
	workflowPersistError.set(null);
	workflowState.set(null);
};

<script lang="ts">
	// Shared workspace chrome for every CloudMR workflow, mounted once in the
	// MAIN chat (Chat.svelte, not side chats). Renders nothing for chats
	// without a workflow, so ordinary Open WebUI chats are unchanged.
	//
	// Layout: a progress strip under the chat navbar, a collapsible experiment
	// panel on the right, and a reserved bottom-right slot for the future
	// diagnostic assistant. Positioned against the chat column (which is
	// `relative`); the strip is the only element in normal flow.
	import { getContext, onDestroy, onMount } from 'svelte';
	import { mobile, user } from '$lib/stores';
	import { getChatContext } from '$lib/components/chat/context';
	import { MODULES } from '$lib/cloudmr/modules';
	import {
		experimentPanelOpen,
		syncChat,
		workflowPersistError,
		workflowState
	} from '$lib/cloudmr/state';
	import AdjustmentsHorizontal from '$lib/components/icons/AdjustmentsHorizontal.svelte';
	import WorkflowIcon from '../WorkflowIcon.svelte';
	import WorkflowProgress from './WorkflowProgress.svelte';
	import ExperimentPanel from './ExperimentPanel.svelte';
	import AssistantSlot from './AssistantSlot.svelte';

	/** Set when Open WebUI's navbar overlaps the content below it (its -mb-12); the strip then sits clear of it. */
	export let belowOverlayNavbar = false;

	const i18n = getContext<any>('i18n');
	const { chatId, temporary } = getChatContext();

	// Follow the chat on screen and the signed-in user.
	$: void syncChat($chatId, $user?.id, localStorage.token);

	// Only chats that exist get the workspace; a new chat shows its draft on the
	// landing view (CloudMRHome) until the first message creates it.
	$: state = $workflowState && $workflowState.chatId ? $workflowState : null;
	$: module = state ? MODULES[state.workflowType] : null;
	$: stageLabel = module && state ? module.stages[state.current.stage]?.label : '';

	let strip: HTMLDivElement | undefined;
	let stripHeight = 0;
	$: panelTop = strip && stripHeight ? strip.offsetTop + stripHeight + 6 : 0;

	// The panel overlays the chat on phones, so it starts closed there.
	onMount(() => {
		if ($mobile) experimentPanelOpen.set(false);
	});
	onDestroy(() => experimentPanelOpen.set(true));
</script>

{#if state && module && !$temporary}
	<div
		bind:this={strip}
		bind:clientHeight={stripHeight}
		class="z-20 flex w-full shrink-0 items-center gap-2 {belowOverlayNavbar ? 'mt-12' : ''} border-b border-base-50 px-3 py-1.5 dark:border-base-850/60"
		data-cloudmr-workspace={module.id}
	>
		<span class="flex items-center gap-1.5 text-xs font-medium text-base-700 dark:text-base-200">
			<WorkflowIcon type={module.id} className="size-3.5" />
			{$i18n.t(module.title)}
		</span>
		<span class="hidden text-xs text-base-400 @lg:inline" title={$i18n.t(stageLabel)}>·</span>
		<div class="min-w-0 flex-1">
			<WorkflowProgress {state} {module} />
		</div>
		<span
			class="hidden shrink-0 rounded-full border border-base-200 px-1.5 py-0.5 text-[0.625rem] uppercase tracking-wide text-base-500 @md:inline dark:border-base-800"
			title={$i18n.t('Workflow structure only. CloudMR tools are not connected.')}
			>{$i18n.t('Preview')}</span
		>
		<button
			type="button"
			class="flex shrink-0 items-center gap-1 rounded-lg px-2 py-1 text-xs text-base-600 transition hover:bg-base-100 dark:text-base-300 dark:hover:bg-base-850"
			aria-expanded={$experimentPanelOpen}
			aria-controls="cloudmr-experiment-panel"
			on:click={() => experimentPanelOpen.set(!$experimentPanelOpen)}
		>
			<AdjustmentsHorizontal className="size-3.5" />
			{$i18n.t('Experiment')}
		</button>
	</div>

	{#if $workflowPersistError}
		<div class="z-20 shrink-0 px-3 py-1 text-xs text-red-600 dark:text-red-400" role="status">
			{$i18n.t($workflowPersistError)}
		</div>
	{/if}

	{#if $experimentPanelOpen && panelTop}
		<div
			id="cloudmr-experiment-panel"
			class="absolute inset-x-2 bottom-24 z-30 md:left-auto md:w-[22rem]"
			style="top: {panelTop}px"
		>
			{#key state.chatId}
				<ExperimentPanel {state} {module} onClose={() => experimentPanelOpen.set(false)} />
			{/key}
		</div>
	{/if}

	<AssistantSlot />
{/if}

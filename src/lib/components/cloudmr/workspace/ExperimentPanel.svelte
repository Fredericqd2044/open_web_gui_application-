<script lang="ts">
	import { getContext } from 'svelte';
	import type { ModuleDefinition, StageDefinition } from '$lib/cloudmr/modules';
	import type { WorkflowState } from '$lib/cloudmr/types';
	import XMark from '$lib/components/icons/XMark.svelte';
	import FileSelector from '../panel/FileSelector.svelte';
	import ExperimentSetup from '../panel/ExperimentSetup.svelte';
	import ValidationFeedback from '../panel/ValidationFeedback.svelte';
	import ApprovalCard from '../panel/ApprovalCard.svelte';
	import JobStatus from '../panel/JobStatus.svelte';
	import ResultViewer from '../panel/ResultViewer.svelte';
	import HandoffStatus from '../panel/HandoffStatus.svelte';
	const i18n = getContext<any>('i18n');

	export let state: WorkflowState;
	export let module: ModuleDefinition;
	export let onClose: () => void = () => {};

	// Which stage the panel shows; a view choice only, not workflow state.
	let viewedStage = state.current.stage;
	$: if (viewedStage >= module.stages.length) viewedStage = 0;
	$: definition = module.stages[viewedStage] as StageDefinition;
	$: stage = state.stages[viewedStage];
	$: current = state.stages[viewedStage]?.step;
	$: has = (id: string) => definition.steps.some((s) => s.id === id);
	$: label = (id: string) => definition.steps.find((s) => s.id === id)?.label ?? id;
</script>

<aside
	class="flex h-full flex-col overflow-hidden rounded-2xl border border-base-100 bg-base-0 shadow-lg dark:border-base-850 dark:bg-base-900"
	aria-label={$i18n.t('Experiment workspace')}
	data-cloudmr-panel={module.id}
>
	<header
		class="flex items-start justify-between gap-2 border-b border-base-100 px-3 py-2.5 dark:border-base-850"
	>
		<div class="min-w-0">
			<div class="text-sm font-medium text-base-800 dark:text-base-100">
				{$i18n.t('Experiment')}
			</div>
			<div class="truncate text-xs text-base-500">
				{$i18n.t(module.title)} ·
				<span class="font-mono" title={state.workflowInstanceId}
					>{state.workflowInstanceId.slice(0, 8)}</span
				>
			</div>
		</div>
		<button
			type="button"
			class="rounded-md p-1 text-base-500 hover:text-base-900 dark:hover:text-base-0"
			aria-label={$i18n.t('Close experiment panel')}
			on:click={onClose}
		>
			<XMark className="size-4" strokeWidth="2" />
		</button>
	</header>

	{#if module.stages.length > 1}
		<div
			class="flex gap-1 overflow-x-auto border-b border-base-100 px-3 py-2 scrollbar-none dark:border-base-850"
		>
			{#each module.stages as s, i (s.id)}
				<button
					type="button"
					class="shrink-0 rounded-lg px-2 py-1 text-[0.6875rem] {i === viewedStage
						? 'bg-base-100 text-base-800 dark:bg-base-850 dark:text-base-100'
						: 'text-base-500 hover:text-base-800 dark:hover:text-base-100'}"
					aria-pressed={i === viewedStage}
					on:click={() => (viewedStage = i)}>{$i18n.t(s.label)}</button
				>
			{/each}
		</div>
	{/if}

	<div class="flex-1 space-y-2 overflow-y-auto px-3 py-3" data-cloudmr-stage={definition.id}>
		{#if has('inputs')}<FileSelector {stage} active={current === 'inputs'} />{/if}
		{#if has('configuration')}
			<ExperimentSetup
				{stage}
				label={label('configuration')}
				active={current === 'configuration'}
			/>
		{/if}
		{#if has('validation')}<ValidationFeedback {stage} active={current === 'validation'} />{/if}
		{#if has('approval')}<ApprovalCard {stage} active={current === 'approval'} />{/if}
		{#if has('submission') || has('monitoring')}
			<JobStatus {stage} active={current === 'submission' || current === 'monitoring'} />
		{/if}
		{#if has('handoff')}<HandoffStatus active={current === 'handoff'} />{/if}
		{#if has('results')}
			<ResultViewer {stage} label={label('results')} active={current === 'results'} />
		{/if}
	</div>

	<footer
		class="border-t border-base-100 px-3 py-2 text-[0.6875rem] text-base-400 dark:border-base-850"
	>
		{$i18n.t(
			'Structure preview. No CloudMR data is shown and nothing is sent to CloudMR from this panel.'
		)}
	</footer>
</aside>

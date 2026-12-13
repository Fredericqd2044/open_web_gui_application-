<script lang="ts">
	import { getContext } from 'svelte';
	import type { ModuleDefinition } from '$lib/cloudmr/modules';
	import type { WorkflowState } from '$lib/cloudmr/types';
	const i18n = getContext<any>('i18n');

	export let state: WorkflowState;
	export let module: ModuleDefinition;

	$: stageIndex = state.current.stage;
	$: stage = module.stages[stageIndex];
	$: stepIndex = Math.max(
		0,
		stage.steps.findIndex((s) => s.id === state.stages[stageIndex]?.step)
	);
</script>

<ol
	class="flex min-w-0 items-center gap-1 overflow-x-auto scrollbar-none"
	aria-label={$i18n.t('Workflow progress')}
>
	{#if module.stages.length > 1}
		{#each module.stages as s, i (s.id)}
			<li
				class="shrink-0 rounded-full px-2 py-0.5 text-[0.6875rem] {i === stageIndex
					? 'bg-base-800 text-base-0 dark:bg-base-100 dark:text-base-900'
					: 'bg-base-100 text-base-500 dark:bg-base-850'}"
				aria-current={i === stageIndex ? 'step' : undefined}
				title={$i18n.t(s.label)}
			>
				{i + 1}
			</li>
		{/each}
		<li class="mx-1 h-3 w-px shrink-0 bg-base-200 dark:bg-base-800" aria-hidden="true"></li>
	{/if}
	{#each stage.steps as s, i (s.id)}
		<li
			class="shrink-0 whitespace-nowrap text-[0.6875rem] {i === stepIndex
				? 'font-medium text-base-800 dark:text-base-100'
				: 'text-base-400 dark:text-base-500'}"
			aria-current={i === stepIndex ? 'step' : undefined}
		>
			{$i18n.t(s.label)}{#if i < stage.steps.length - 1}<span
					class="mx-1 text-base-300 dark:text-base-700">›</span
				>{/if}
		</li>
	{/each}
</ol>

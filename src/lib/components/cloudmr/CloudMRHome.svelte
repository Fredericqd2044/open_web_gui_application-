<script lang="ts">
	// CloudMR entry block on the new-chat page. Open WebUI's own branding on the
	// page is untouched; CloudMR branding is added alongside it (see LICENSE).
	import { getContext } from 'svelte';
	import { models } from '$lib/stores';
	import { getChatContext } from '$lib/components/chat/context';
	import { CLOUDMR_MODEL_ID, MODULES, MODULE_ORDER, workflowHref } from '$lib/cloudmr/modules';
	import { workflowState } from '$lib/cloudmr/state';
	import WorkflowCard from './WorkflowCard.svelte';
	import WorkflowIcon from './WorkflowIcon.svelte';

	const i18n = getContext<any>('i18n');
	const { temporary } = getChatContext();

	// Until the model list arrives a link could not say whether to preselect the
	// CloudMR model, so workflows can be opened only once it has loaded.
	$: modelsLoaded = $models !== null;
	$: modelAvailable = ($models ?? []).some((m) => m.id === CLOUDMR_MODEL_ID);
</script>

<section class="mx-auto w-full max-w-3xl px-5 pb-2 text-left" aria-labelledby="cloudmr-home-title">
	<div class="mb-3">
		<h2 id="cloudmr-home-title" class="text-base font-medium text-base-800 dark:text-base-100">
			CloudMR
		</h2>
		<p class="text-sm text-base-500 dark:text-base-400">
			{$i18n.t(
				'Simulate MRI experiments, analyze signal-to-noise ratio, or chain both. Pick a workflow, or just ask below.'
			)}
		</p>
	</div>

	{#if $workflowState && !$temporary}
		{@const module = MODULES[$workflowState.workflowType]}
		<div
			class="flex items-start gap-3 rounded-2xl border border-base-100 p-4 dark:border-base-850"
			data-cloudmr-draft={module.id}
		>
			<span
				class="flex size-8 shrink-0 items-center justify-center rounded-lg bg-base-100 dark:bg-base-850"
			>
				<WorkflowIcon type={module.id} />
			</span>
			<div class="min-w-0 flex-1">
				<div class="text-sm font-medium text-base-800 dark:text-base-100">
					{$i18n.t('New {{name}} workspace', { name: $i18n.t(module.title) })}
				</div>
				<p class="text-xs leading-5 text-base-500 dark:text-base-400">
					{$i18n.t(module.description)}
					{$i18n.t('Describe what you need below. The workspace is saved with this conversation.')}
				</p>
			</div>
			<a
				href="/"
				class="shrink-0 text-xs text-base-500 hover:text-base-800 dark:hover:text-base-100"
				>{$i18n.t('Change')}</a
			>
		</div>
	{:else}
		<div class="grid grid-cols-1 gap-2.5 @md:grid-cols-3">
			{#each MODULE_ORDER as id (id)}
				<WorkflowCard
					module={MODULES[id]}
					href={workflowHref(id, modelAvailable)}
					disabled={$temporary || !modelsLoaded}
				/>
			{/each}
		</div>
	{/if}

	{#if $temporary}
		<p class="mt-2 text-xs text-base-500">
			{$i18n.t(
				'CloudMR workflows need a saved conversation. Turn off temporary chat to start one.'
			)}
		</p>
	{:else if modelsLoaded && !modelAvailable}
		<p class="mt-2 text-xs text-base-500">
			{$i18n.t('The CloudMR model is not available to your account, so workflows open without it.')}
		</p>
	{/if}
</section>

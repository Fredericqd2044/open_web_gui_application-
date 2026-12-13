<script lang="ts">
	import { getContext } from 'svelte';
	import type { ModuleDefinition } from '$lib/cloudmr/modules';
	import WorkflowIcon from './WorkflowIcon.svelte';

	const i18n = getContext<any>('i18n');

	export let module: ModuleDefinition;
	export let href: string;
	export let disabled = false;
</script>

<a
	{href}
	data-cloudmr-workflow={module.id}
	aria-disabled={disabled}
	class="group flex h-full flex-col gap-2 rounded-2xl border border-base-100 bg-base-0/70 p-4 text-left transition hover:border-base-200 hover:bg-base-50 dark:border-base-850 dark:bg-base-900/70 dark:hover:border-base-800 dark:hover:bg-base-850 {disabled
		? 'pointer-events-none opacity-50'
		: ''}"
>
	<div class="flex items-center gap-2 text-base-800 dark:text-base-100">
		<span
			class="flex size-7 items-center justify-center rounded-lg bg-base-100 text-base-700 dark:bg-base-850 dark:text-base-200"
		>
			<WorkflowIcon type={module.id} />
		</span>
		<span class="text-sm font-medium">{$i18n.t(module.title)}</span>
	</div>
	<p class="text-xs leading-5 text-base-500 dark:text-base-400">{$i18n.t(module.description)}</p>
	<span
		class="mt-auto text-xs text-base-400 transition group-hover:text-base-700 dark:text-base-500 dark:group-hover:text-base-200"
	>
		{$i18n.t('Open workspace')} →
	</span>
</a>

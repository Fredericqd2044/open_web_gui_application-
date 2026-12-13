<script lang="ts">
	// Frame shared by the experiment panel sections. Phase 1: every section is a
	// labelled placeholder; nothing here talks to CloudMR.
	import { getContext } from 'svelte';
	const i18n = getContext<any>('i18n');

	export let title: string;
	export let active = false;
	export let connected = false;
</script>

<section
	class="rounded-xl border px-3 py-2.5 {active
		? 'border-base-300 dark:border-base-700'
		: 'border-base-100 dark:border-base-850'}"
	data-cloudmr-section={title}
>
	<div class="mb-1 flex items-center justify-between gap-2">
		<h4 class="text-xs font-medium text-base-700 dark:text-base-200">{$i18n.t(title)}</h4>
		{#if !connected}
			<span
				class="rounded-full bg-base-100 px-1.5 py-0.5 text-[0.625rem] uppercase tracking-wide text-base-500 dark:bg-base-850"
				>{$i18n.t('Not connected')}</span
			>
		{/if}
	</div>
	<div class="text-xs leading-5 text-base-500 dark:text-base-400">
		<slot />
	</div>
</section>

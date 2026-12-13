<script lang="ts">
	import { getContext } from 'svelte';
	const i18n = getContext<any>('i18n');

	export let heading: string;
	export let body: string[] = [];
</script>

<div
	class="rounded-2xl border border-dashed border-base-200 p-6 dark:border-base-800"
	data-cloudmr-placeholder
>
	<div class="mb-1 text-sm font-medium text-base-800 dark:text-base-100">{$i18n.t(heading)}</div>
	{#each body as line}
		<p class="text-sm text-base-500 dark:text-base-400">{$i18n.t(line)}</p>
	{/each}
	<p class="mt-3 text-xs text-base-400">
		{$i18n.t('Not connected to CloudMR yet. No data is shown.')}
	</p>
</div>

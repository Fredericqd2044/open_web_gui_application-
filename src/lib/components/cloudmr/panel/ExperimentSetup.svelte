<script lang="ts">
	import { getContext } from 'svelte';
	import type { StageState } from '$lib/cloudmr/types';
	import PanelSection from './PanelSection.svelte';
	const i18n = getContext<any>('i18n');

	export let stage: StageState;
	export let label = 'Configuration';
	export let active = false;

	$: entries = Object.entries(stage.configuration);
</script>

<PanelSection title={label} {active}>
	{#if entries.length}
		<dl class="grid grid-cols-[auto_1fr] gap-x-2">
			{#each entries as [key, value] (key)}
				<dt class="font-medium">{key}</dt>
				<dd class="truncate">
					{typeof value === 'object' ? JSON.stringify(value) : String(value)}
				</dd>
			{/each}
		</dl>
	{:else}
		{$i18n.t('No configuration yet. CloudMR Brain will propose one in the conversation.')}
	{/if}
	{#if stage.configurationRevision !== null}
		<div class="mt-1">{$i18n.t('Revision')} {stage.configurationRevision}</div>
	{/if}
</PanelSection>

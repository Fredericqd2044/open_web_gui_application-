<script lang="ts">
	import { getContext } from 'svelte';
	import type { StageState } from '$lib/cloudmr/types';
	import PanelSection from './PanelSection.svelte';
	const i18n = getContext<any>('i18n');

	export let stage: StageState;
	export let active = false;
</script>

<PanelSection title="Job status" {active}>
	{#if stage.jobIds.length}
		{#each stage.jobIds as id (id)}<div class="font-mono">{id}</div>{/each}
		<div>
			{$i18n.t('Last known status')}: {stage.execution.lastKnownStatus}
			{#if stage.execution.observedAt}({new Date(stage.execution.observedAt).toLocaleString()}){/if}
		</div>
	{:else}
		{$i18n.t('No job submitted. Live status comes from CloudMR and is not connected yet.')}
	{/if}
</PanelSection>

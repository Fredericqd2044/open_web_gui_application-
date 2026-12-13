<script lang="ts">
	// CloudMR input files (CloudMR storage, /api/data), NOT Open WebUI uploads.
	import { getContext } from 'svelte';
	import type { StageState } from '$lib/cloudmr/types';
	import PanelSection from './PanelSection.svelte';
	const i18n = getContext<any>('i18n');

	export let stage: StageState;
	export let active = false;
</script>

<PanelSection title="Input files" {active}>
	{#if stage.inputFileIds.length}
		<ul>
			{#each stage.inputFileIds as id (id)}<li class="font-mono">{id}</li>{/each}
		</ul>
	{:else}
		{$i18n.t(
			'No CloudMR files selected. File selection from CloudMR storage is not connected yet.'
		)}
	{/if}
</PanelSection>

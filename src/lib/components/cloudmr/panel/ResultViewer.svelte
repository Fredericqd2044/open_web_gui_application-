<script lang="ts">
	// Result references only. Download links are short-lived and will be
	// requested on demand; they are never stored in workflow state.
	import { getContext } from 'svelte';
	import type { StageState } from '$lib/cloudmr/types';
	import PanelSection from './PanelSection.svelte';
	const i18n = getContext<any>('i18n');

	export let stage: StageState;
	export let label = 'Results';
	export let active = false;
</script>

<PanelSection title={label} {active}>
	{#if stage.results.length}
		{#each stage.results as result (result.jobId + result.kind)}
			<div><span class="font-mono">{result.jobId}</span> · {result.kind}</div>
		{/each}
	{:else}
		{$i18n.t('No results yet. Result retrieval is not connected yet.')}
	{/if}
</PanelSection>

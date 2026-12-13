<script lang="ts">
	import type { WorkflowType } from '$lib/cloudmr/types';
	import Cube from '$lib/components/icons/Cube.svelte';
	import ChartBar from '$lib/components/icons/ChartBar.svelte';
	import ArrowRight from '$lib/components/icons/ArrowRight.svelte';

	export let type: WorkflowType;
	export let className = 'size-4';
</script>

{#if type === 'camrie'}
	<Cube {className} strokeWidth="1.75" />
{:else if type === 'mroptimum'}
	<ChartBar {className} strokeWidth="1.75" />
{:else}
	<ArrowRight {className} strokeWidth="1.75" />
{/if}

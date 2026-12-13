<script lang="ts">
	import { getContext } from 'svelte';
	import type { StageState } from '$lib/cloudmr/types';
	import PanelSection from './PanelSection.svelte';
	const i18n = getContext<any>('i18n');

	export let stage: StageState;
	export let active = false;

	const LABELS = {
		not_started: 'Not validated',
		pending: 'Validating',
		passed: 'Passed',
		failed: 'Failed',
		unknown: 'Unknown'
	};
</script>

<PanelSection title="Validation" {active}>
	<div>{$i18n.t(LABELS[stage.validation.status])}</div>
	{#each stage.validation.messages as message}<div>· {message}</div>{/each}
	{#if stage.validation.status === 'not_started'}
		<div>{$i18n.t('Validation is performed by CloudMR Brain and is not connected yet.')}</div>
	{/if}
</PanelSection>

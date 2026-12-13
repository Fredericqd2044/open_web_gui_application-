<script lang="ts">
	// Sequential stage 2: CAMRIE output -> MR Optimum compatibility preparation
	// (Brain tool prepare_camrie_output_for_mroptimum). Placeholder only.
	import { getContext } from 'svelte';
	import PanelSection from './PanelSection.svelte';
	const i18n = getContext<any>('i18n');

	export let active = false;
</script>

<PanelSection title="Compatibility preparation" {active}>
	{$i18n.t(
		'Prepares completed CAMRIE outputs as MR Optimum inputs. Cross-application preparation is not connected yet.'
	)}
</PanelSection>

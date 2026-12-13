<script lang="ts">
	// Displays approval status only. The frontend never creates, stores or
	// forwards approval signatures; CloudMR verifies approvals server-side.
	import { getContext } from 'svelte';
	import type { StageState } from '$lib/cloudmr/types';
	import PanelSection from './PanelSection.svelte';
	const i18n = getContext<any>('i18n');

	export let stage: StageState;
	export let active = false;

	const LABELS = {
		not_requested: 'No approval requested',
		requested: 'Waiting for your approval',
		granted: 'Approved (as reported by CloudMR)',
		expired: 'Approval expired',
		rejected: 'Approval rejected'
	};
</script>

<PanelSection title="Approval" {active}>
	<div>{$i18n.t(LABELS[stage.approval.status])}</div>
	<div>
		{$i18n.t('Job submission is disabled in this version. Nothing can be approved or submitted.')}
	</div>
</PanelSection>

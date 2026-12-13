<script lang="ts">
	import CloudMRPage from '$lib/components/cloudmr/CloudMRPage.svelte';
	import ComingSoon from '$lib/components/cloudmr/ComingSoon.svelte';
</script>

<CloudMRPage title="My Jobs">
	<ComingSoon
		heading="CloudMR jobs"
		body={[
			'Your CAMRIE and MR Optimum jobs from all workflows will be listed here.',
			'Job status always comes from CloudMR, which remains the source of truth.'
		]}
	/>
</CloudMRPage>

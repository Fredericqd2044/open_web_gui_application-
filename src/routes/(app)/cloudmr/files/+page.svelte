<script lang="ts">
	import CloudMRPage from '$lib/components/cloudmr/CloudMRPage.svelte';
	import ComingSoon from '$lib/components/cloudmr/ComingSoon.svelte';
</script>

<CloudMRPage title="My Files">
	<ComingSoon
		heading="CloudMR files"
		body={[
			'Scientific input files stored in your CloudMR account will be listed here, for use in any workflow.',
			'These are separate from files uploaded to Open WebUI conversations.'
		]}
	/>
</CloudMRPage>

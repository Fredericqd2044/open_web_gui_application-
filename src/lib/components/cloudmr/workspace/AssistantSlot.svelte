<script lang="ts">
	// Reserved bottom-right area for the future shared diagnostic assistant.
	// Phase 1: intentionally empty. The assistant will read `currentWorkflow`
	// (src/lib/cloudmr/state.ts) and must not keep its own experiment state.
</script>

<div
	class="pointer-events-none absolute bottom-4 right-4 z-20 hidden size-14 md:block"
	data-cloudmr-slot="diagnostic-assistant"
	aria-hidden="true"
></div>

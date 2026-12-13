<script lang="ts">
	// Page frame for CloudMR pages outside the chat (My Jobs, My Files),
	// modelled on Open WebUI's HomeLayout.
	import { getContext } from 'svelte';
	import { WEBUI_NAME, mobile, showSidebar } from '$lib/stores';
	import Tooltip from '$lib/components/common/Tooltip.svelte';
	import PageTitle from '$lib/components/common/PageTitle.svelte';
	import SidebarIcon from '$lib/components/icons/Sidebar.svelte';

	const i18n = getContext<any>('i18n');

	export let title: string;
</script>

<PageTitle title={$i18n.t(title) + ' / ' + $WEBUI_NAME} />

<div
	class="flex h-full max-h-full w-full max-w-full flex-col transition-width duration-200 ease-in-out {$showSidebar
		? 'md:max-w-[calc(100%-var(--sidebar-width))]'
		: ''}"
>
	<nav class="drag-region flex w-full items-center gap-2 px-2.5 pt-2">
		{#if $mobile}
			<Tooltip content={$showSidebar ? $i18n.t('Close Sidebar') : $i18n.t('Open Sidebar')}>
				<button
					class="flex rounded-lg p-1.5 transition hover:bg-base-100 dark:hover:bg-base-850"
					aria-label={$showSidebar ? $i18n.t('Close Sidebar') : $i18n.t('Open Sidebar')}
					on:click={() => showSidebar.set(!$showSidebar)}
				>
					<SidebarIcon className="size-4" />
				</button>
			</Tooltip>
		{/if}
		<h1 class="text-base font-medium text-base-800 dark:text-base-100">{$i18n.t(title)}</h1>
	</nav>
	<div class="flex-1 overflow-y-auto px-4 py-4">
		<div class="mx-auto max-w-3xl">
			<slot />
		</div>
	</div>
</div>

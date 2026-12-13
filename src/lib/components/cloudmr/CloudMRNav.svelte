<script lang="ts">
	// CloudMR section of the sidebar. "New Chat", search and conversation
	// history stay where Open WebUI puts them; this adds the CloudMR entries.
	import { getContext } from 'svelte';
	import { page } from '$app/stores';
	import { mobile, models, showSettings, showSidebar } from '$lib/stores';
	import { CLOUDMR_MODEL_ID, MODULES, MODULE_ORDER, workflowHref } from '$lib/cloudmr/modules';
	import Home from '$lib/components/icons/Home.svelte';
	import QueueList from '$lib/components/icons/QueueList.svelte';
	import Folder from '$lib/components/icons/Folder.svelte';
	import User from '$lib/components/icons/User.svelte';
	import WorkflowIcon from './WorkflowIcon.svelte';

	const i18n = getContext<any>('i18n');

	// Workflow links wait for the model list, as on the home page.
	$: modelsLoaded = $models !== null;
	$: modelAvailable = ($models ?? []).some((m) => m.id === CLOUDMR_MODEL_ID);
	$: activeWorkflow = $page.url.pathname === '/' ? $page.url.searchParams.get('workflow') : null;
	$: path = $page.url.pathname;

	const close = () => {
		if ($mobile) showSidebar.set(false);
	};

	const itemClass = (active: boolean) =>
		`grow flex items-center gap-2 rounded-xl px-2 py-1.5 text-[0.8125rem] leading-5 transition hover:bg-base-100 dark:hover:bg-base-900 ${
			active ? 'bg-base-100 dark:bg-base-900' : ''
		}`;
</script>

<nav
	class="px-1 pt-1 pb-0.5 text-base-700 dark:text-base-300"
	aria-label={$i18n.t('CloudMR')}
	id="cloudmr-sidebar-nav"
>
	<div class="px-2 pb-1 pt-1.5 text-xs font-medium text-base-400 dark:text-base-500">CloudMR</div>

	<a
		class={itemClass(path === '/' && !activeWorkflow)}
		href="/"
		on:click={close}
		data-cloudmr-nav="home"
	>
		<Home className="size-4" strokeWidth="2" />
		<span>{$i18n.t('Home')}</span>
	</a>

	{#each MODULE_ORDER as id (id)}
		<a
			class="{itemClass(activeWorkflow === id)} {modelsLoaded ? '' : 'pointer-events-none opacity-50'}"
			href={workflowHref(id, modelAvailable)}
			aria-disabled={!modelsLoaded}
			on:click={close}
			data-cloudmr-nav={id}
		>
			<WorkflowIcon type={id} className="size-4" />
			<span>{$i18n.t(MODULES[id].title)}</span>
		</a>
	{/each}

	<a
		class={itemClass(path.startsWith('/cloudmr/jobs'))}
		href="/cloudmr/jobs"
		on:click={close}
		data-cloudmr-nav="jobs"
	>
		<QueueList className="size-4" strokeWidth="2" />
		<span>{$i18n.t('My Jobs')}</span>
	</a>
	<a
		class={itemClass(path.startsWith('/cloudmr/files'))}
		href="/cloudmr/files"
		on:click={close}
		data-cloudmr-nav="files"
	>
		<Folder className="size-4" strokeWidth="2" />
		<span>{$i18n.t('My Files')}</span>
	</a>
	<button
		type="button"
		class="w-full {itemClass(false)}"
		on:click={() => {
			close();
			showSettings.set('account');
		}}
		data-cloudmr-nav="account"
	>
		<User className="size-4" />
		<span>{$i18n.t('Account')}</span>
	</button>
</nav>

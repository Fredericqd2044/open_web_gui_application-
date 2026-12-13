/**
 * The three CloudMR workflow modules, defined as data.
 *
 * CAMRIE and MR Optimum each have one stage. The sequential workflow is
 * composed from the same stage definitions plus a handoff stage, so no module
 * logic is duplicated.
 */
import type { LifecycleStep, WorkflowType } from './types';

export interface StepDefinition {
	id: LifecycleStep;
	label: string;
}

export interface StageDefinition {
	id: string;
	label: string;
	appId: 'camrie' | 'mroptimum';
	steps: StepDefinition[];
}

export interface ModuleDefinition {
	id: WorkflowType;
	title: string;
	description: string;
	stages: StageDefinition[];
}

const step = (id: LifecycleStep, label: string): StepDefinition => ({ id, label });

const EXECUTION_STEPS: StepDefinition[] = [
	step('inputs', 'Input collection'),
	step('configuration', 'Configuration'),
	step('validation', 'Validation'),
	step('approval', 'User approval'),
	step('submission', 'Job submission'),
	step('monitoring', 'Execution monitoring'),
	step('results', 'Result retrieval')
];

const CAMRIE_STAGE: StageDefinition = {
	id: 'camrie',
	label: 'CAMRIE simulation',
	appId: 'camrie',
	steps: EXECUTION_STEPS.map((s) =>
		s.id === 'configuration' ? step('configuration', 'Simulation configuration') : s
	)
};

const MROPTIMUM_STAGE: StageDefinition = {
	id: 'mroptimum',
	label: 'MR Optimum SNR analysis',
	appId: 'mroptimum',
	steps: EXECUTION_STEPS.map((s) =>
		s.id === 'configuration' ? step('configuration', 'Experiment configuration') : s
	)
};

export const MODULES: Record<WorkflowType, ModuleDefinition> = {
	camrie: {
		id: 'camrie',
		title: 'CAMRIE',
		description: 'Configure and execute MRI simulations.',
		stages: [CAMRIE_STAGE]
	},
	mroptimum: {
		id: 'mroptimum',
		title: 'MR Optimum',
		description: 'Perform MRI signal-to-noise ratio analysis.',
		stages: [MROPTIMUM_STAGE]
	},
	sequential: {
		id: 'sequential',
		title: 'Sequential Workflow',
		description: 'Connect CAMRIE simulation with MR Optimum analysis.',
		stages: [
			{
				...CAMRIE_STAGE,
				id: 'camrie-run',
				label: 'Stage 1 · CAMRIE simulation',
				steps: CAMRIE_STAGE.steps.filter((s) => s.id !== 'results')
			},
			{
				id: 'handoff',
				label: 'Stage 2 · CAMRIE output preparation',
				appId: 'camrie',
				steps: [
					step('results', 'CAMRIE output retrieval'),
					step('handoff', 'Compatibility preparation')
				]
			},
			{
				...MROPTIMUM_STAGE,
				id: 'mroptimum-run',
				label: 'Stage 3 · MR Optimum analysis',
				steps: MROPTIMUM_STAGE.steps.filter((s) => s.id !== 'results')
			},
			{
				id: 'final-results',
				label: 'Stage 4 · Final results',
				appId: 'mroptimum',
				steps: [step('results', 'Final result retrieval')]
			}
		]
	}
};

export const MODULE_ORDER: WorkflowType[] = ['camrie', 'mroptimum', 'sequential'];

export const isWorkflowType = (value: unknown): value is WorkflowType =>
	typeof value === 'string' && Object.prototype.hasOwnProperty.call(MODULES, value);

/** The Open WebUI model served by the CloudMR adapter. */
export const CLOUDMR_MODEL_ID = 'cloudmr-brain';

export const workflowHref = (type: WorkflowType, modelAvailable: boolean) =>
	`/?workflow=${type}${modelAvailable ? `&model=${CLOUDMR_MODEL_ID}` : ''}`;

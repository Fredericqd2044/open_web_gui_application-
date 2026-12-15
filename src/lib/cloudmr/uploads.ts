/**
 * .dat attachments go to CloudMR storage, never to Open WebUI.
 *
 * Open WebUI's own upload (POST /api/v1/files) extracts text from every file
 * and embeds it for retrieval. A raw MR data file (.dat) is binary: that
 * pipeline produced tens of thousands of garbage chunks and ran for hours.
 * So .dat attachments are intercepted before Open WebUI sees them and sent
 * through the existing CloudMR multipart upload API instead:
 *
 *   1. MD5 of the file (CloudMR requires it at initiate).
 *   2. POST /cloudmr-api/uploads            -> CloudMR adapter -> upload_initiate
 *      The adapter returns an opaque upload handle and presigned part URLs.
 *   3. PUT each 10 MiB part straight to S3 (progress, retries, cancellable).
 *   4. POST /cloudmr-api/uploads/{id}/complete -> upload_finalize, then the
 *      adapter confirms the file is listed under the user's CloudMR account.
 *   5. Before the message is sent, POST /cloudmr-api/uploads/attachments
 *      binds the finished uploads to that user message; the adapter gives
 *      CloudMR Brain their CloudMR file IDs.
 *
 * The adapter is same-origin (the Open WebUI gateway proxies /cloudmr-api/),
 * authenticated with the Open WebUI session token. It never returns S3 keys,
 * S3 upload IDs or CloudMR tokens; the browser holds only the handle and the
 * short-lived part URLs.
 */

import { md5Blob } from './md5';

export const CLOUDMR_UPLOAD_API = '/cloudmr-api/uploads';
export const CLOUDMR_FILE_TYPE = 'cloudmr_file';

export const isDatFile = (name: unknown): boolean =>
	typeof name === 'string' && name.toLowerCase().endsWith('.dat');

export class CloudMRUploadError extends Error {
	code: string;
	status?: number;
	linkUrl?: string;

	constructor(code: string, message: string, extra: { status?: number; linkUrl?: string } = {}) {
		super(message);
		this.name = 'CloudMRUploadError';
		this.code = code;
		this.status = extra.status;
		// Only the adapter's own linking page; anything else is dropped.
		if (
			extra.linkUrl &&
			/^https?:\/\/[^/?#]+\/link\/start\?code=[A-Za-z0-9_-]+$/.test(extra.linkUrl)
		) {
			this.linkUrl = extra.linkUrl;
		}
	}
}

export const isAbort = (e: unknown): boolean =>
	(e instanceof CloudMRUploadError && e.code === 'aborted') ||
	(e instanceof DOMException && e.name === 'AbortError');

const aborted = () => new CloudMRUploadError('aborted', 'The upload was cancelled.');

export type UploadPhase = 'hashing' | 'uploading' | 'finalizing';

export interface UploadProgress {
	phase: UploadPhase;
	/** Overall progress, 0..1 (hashing ~10%, parts ~88%, finalizing the rest). */
	fraction: number;
}

export interface UploadedCloudMRFile {
	/** Adapter upload handle (used to attach the file to a message). */
	uploadId: string;
	/** CloudMR data ID: the finalized file reference CloudMR Brain uses. */
	fileId: string;
	name: string;
	size: number;
	app: string;
}

export type PutPart = (
	url: string,
	body: Blob,
	onProgress: (loadedBytes: number) => void,
	signal?: AbortSignal
) => Promise<string>;

export interface UploadDeps {
	fetch?: typeof fetch;
	putPart?: PutPart;
	md5?: (
		file: Blob,
		opts: { onProgress?: (f: number) => void; signal?: AbortSignal }
	) => Promise<string>;
	concurrency?: number;
	/** Extra attempts per part after the first one. */
	retries?: number;
	retryDelayMs?: number;
	sleep?: (ms: number) => Promise<void>;
}

const HASH_SHARE = 0.1;
const PARTS_SHARE = 0.88;

const defaultSleep = (ms: number) => new Promise<void>((r) => setTimeout(r, ms));

/** PUT one part to its presigned S3 URL; resolves with the part's ETag. */
export const xhrPutPart: PutPart = (url, body, onProgress, signal) =>
	new Promise((resolve, reject) => {
		if (signal?.aborted) return reject(aborted());
		const xhr = new XMLHttpRequest();
		const onAbort = () => xhr.abort();
		const done = () => signal?.removeEventListener('abort', onAbort);
		xhr.open('PUT', url);
		xhr.upload.onprogress = (e) => onProgress(e.loaded);
		xhr.onload = () => {
			done();
			if (xhr.status >= 200 && xhr.status < 300) {
				// Exposed by the CloudMR data bucket's CORS rule (ExposedHeaders: ETag).
				resolve(xhr.getResponseHeader('ETag') ?? '');
			} else {
				reject(
					new CloudMRUploadError('part_failed', `Uploading part failed (HTTP ${xhr.status}).`, {
						status: xhr.status
					})
				);
			}
		};
		xhr.onerror = () => {
			done();
			reject(new CloudMRUploadError('part_network', 'Network error while uploading to CloudMR.'));
		};
		xhr.onabort = () => {
			done();
			reject(aborted());
		};
		signal?.addEventListener('abort', onAbort);
		xhr.send(body);
	});

const request = async (
	f: typeof fetch,
	token: string,
	path: string,
	method: string,
	body?: unknown,
	signal?: AbortSignal
): Promise<any> => {
	let res: Response;
	try {
		res = await f(`${CLOUDMR_UPLOAD_API}${path}`, {
			method,
			// Bearer only: the upload API ignores cookies.
			headers: {
				Authorization: `Bearer ${token}`,
				Accept: 'application/json',
				...(body !== undefined ? { 'Content-Type': 'application/json' } : {})
			},
			body: body !== undefined ? JSON.stringify(body) : undefined,
			credentials: 'omit',
			signal
		});
	} catch (e) {
		if (isAbort(e) || signal?.aborted) throw aborted();
		throw new CloudMRUploadError('network', 'Could not reach the CloudMR upload service.');
	}
	let data: any = null;
	try {
		data = await res.json();
	} catch {
		data = null;
	}
	if (!res.ok) {
		const err = data?.error;
		throw new CloudMRUploadError(
			typeof err?.code === 'string' ? err.code : `http_${res.status}`,
			typeof err?.message === 'string'
				? err.message
				: `The CloudMR upload service answered HTTP ${res.status}.`,
			{ status: res.status, linkUrl: typeof err?.linkUrl === 'string' ? err.linkUrl : undefined }
		);
	}
	return data;
};

/** Run `task(i)` for i in [0, count) with at most `limit` running at once. */
const pool = async (count: number, limit: number, task: (i: number) => Promise<void>) => {
	let next = 0;
	let failure: unknown = null;
	const worker = async () => {
		while (failure === null && next < count) {
			const i = next++;
			try {
				await task(i);
			} catch (e) {
				failure ??= e;
			}
		}
	};
	await Promise.all(Array.from({ length: Math.min(limit, count) }, worker));
	if (failure !== null) throw failure;
};

/** Upload one .dat file to CloudMR storage; resolves with its finalized reference. */
export const uploadDatFile = async (
	file: File,
	token: string,
	{ onProgress, signal }: { onProgress?: (p: UploadProgress) => void; signal?: AbortSignal } = {},
	deps: UploadDeps = {}
): Promise<UploadedCloudMRFile> => {
	const f = deps.fetch ?? fetch.bind(globalThis);
	const putPart = deps.putPart ?? xhrPutPart;
	const hash = deps.md5 ?? md5Blob;
	const concurrency = Math.max(1, deps.concurrency ?? 3);
	const retries = Math.max(0, deps.retries ?? 3);
	const retryDelay = deps.retryDelayMs ?? 1000;
	const sleep = deps.sleep ?? defaultSleep;

	if (!isDatFile(file.name)) {
		throw new CloudMRUploadError('unsupported_file_type', 'Only .dat files go to CloudMR.');
	}
	if (!(file.size > 0)) throw new CloudMRUploadError('invalid_size', 'The file is empty.');

	let best = 0;
	const report = (phase: UploadPhase, fraction: number) => {
		best = Math.max(best, Math.min(1, fraction)); // never goes backwards (retries)
		onProgress?.({ phase, fraction: best });
	};

	report('hashing', 0);
	let md5: string;
	try {
		md5 = await hash(file, { onProgress: (x) => report('hashing', x * HASH_SHARE), signal });
	} catch (e) {
		if (isAbort(e) || signal?.aborted) throw aborted();
		throw new CloudMRUploadError('read_failed', 'The file could not be read.');
	}

	const init = await request(
		f,
		token,
		'',
		'POST',
		{ name: file.name, size: file.size, md5 },
		signal
	);
	const uploadId: string = init?.uploadId;
	const partSize: number = init?.partSize;
	const urls: string[] = init?.partUrls;
	if (
		typeof uploadId !== 'string' ||
		!(partSize > 0) ||
		!Array.isArray(urls) ||
		urls.length !== Math.ceil(file.size / partSize) ||
		!urls.every((u) => typeof u === 'string' && u.startsWith('https://'))
	) {
		throw new CloudMRUploadError(
			'bad_response',
			'The CloudMR upload service answered unexpectedly.'
		);
	}

	const cancel = () =>
		request(f, token, `/${encodeURIComponent(uploadId)}`, 'DELETE').catch(() => undefined);

	const loaded = new Array<number>(urls.length).fill(0);
	const etags = new Array<string>(urls.length);
	const reportParts = () =>
		report('uploading', HASH_SHARE + (PARTS_SHARE * loaded.reduce((a, b) => a + b, 0)) / file.size);

	try {
		await pool(urls.length, concurrency, async (i) => {
			const start = i * partSize;
			const part = file.slice(start, Math.min(file.size, start + partSize));
			for (let attempt = 0; ; attempt++) {
				if (signal?.aborted) throw aborted();
				try {
					const etag = await putPart(
						urls[i],
						part,
						(bytes) => {
							loaded[i] = Math.min(bytes, part.size);
							reportParts();
						},
						signal
					);
					if (!/^"?[0-9a-fA-F]{32}"?$/.test(etag)) {
						throw new CloudMRUploadError(
							'missing_etag',
							'CloudMR storage did not confirm a part of the upload.'
						);
					}
					etags[i] = etag;
					loaded[i] = part.size;
					reportParts();
					return;
				} catch (e) {
					if (isAbort(e) || signal?.aborted) throw aborted();
					if (attempt >= retries) throw e;
					loaded[i] = 0;
					await sleep(retryDelay * 2 ** attempt);
				}
			}
		});
	} catch (e) {
		void cancel(); // local bookkeeping only; nothing in CloudMR is deleted
		throw isAbort(e) || signal?.aborted ? aborted() : e;
	}

	if (signal?.aborted) {
		void cancel();
		throw aborted();
	}
	report('finalizing', HASH_SHARE + PARTS_SHARE);
	const parts = etags.map((etag, i) => ({ partNumber: i + 1, etag }));
	let done: any;
	for (let attempt = 0; ; attempt++) {
		try {
			// No signal: once the parts are in S3, finishing is cheaper than abandoning.
			done = await request(f, token, `/${encodeURIComponent(uploadId)}/complete`, 'POST', {
				parts
			});
			break;
		} catch (e) {
			// The adapter makes completion idempotent, so transient failures are retried.
			const transient =
				e instanceof CloudMRUploadError && ['network', 'cloudmr_unavailable'].includes(e.code);
			if (!transient || attempt >= 2) throw e;
			await sleep(retryDelay * 2 ** attempt);
		}
	}
	const upload = done?.upload;
	if (upload?.state !== 'finalized' || typeof upload?.fileId !== 'string') {
		throw new CloudMRUploadError('bad_response', 'CloudMR did not confirm the upload.');
	}
	report('finalizing', 1);
	// Name and size are the ones the adapter validated at initiate.
	return {
		uploadId,
		fileId: upload.fileId,
		name: file.name,
		size: file.size,
		app: typeof upload.app === 'string' ? upload.app : ''
	};
};

/** Bind finished CloudMR uploads to the user message about to be sent. */
export const attachCloudMRFiles = async (
	token: string,
	messageId: string,
	uploadIds: string[],
	deps: Pick<UploadDeps, 'fetch'> = {}
): Promise<void> => {
	if (uploadIds.length === 0) return;
	await request(deps.fetch ?? fetch.bind(globalThis), token, '/attachments', 'POST', {
		messageId,
		uploadIds
	});
};

/** CloudMR upload handles attached to a message's files (finished uploads only). */
export const cloudmrUploadIdsOf = (files: any[] | undefined | null): string[] =>
	(files ?? [])
		.filter(
			(f) =>
				f?.type === CLOUDMR_FILE_TYPE &&
				f?.status === 'uploaded' &&
				typeof f?.cloudmr?.uploadId === 'string'
		)
		.map((f) => f.cloudmr.uploadId);

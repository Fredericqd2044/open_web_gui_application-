import { describe, expect, it, vi } from 'vitest';
import {
	CLOUDMR_UPLOAD_API,
	CloudMRUploadError,
	attachCloudMRFiles,
	cloudmrUploadIdsOf,
	isDatFile,
	uploadDatFile,
	type PutPart
} from './uploads';

const MiB = 1024 * 1024;
const PART = 10 * MiB;
const ETAG = '"9b2cf535f27731c974343645a3985328"';
const FILE_ID = '6f1d3c2a-7b4e-4d8f-9a0b-1c2d3e4f5a6b';

const datFile = (size: number, name = 'BrainSingleSliceSignal.dat') =>
	new File([new Uint8Array(size)], name);

type Call = { url: string; method: string; body: any; headers: Record<string, string> };

/** The adapter's /cloudmr-api/uploads API, in memory. */
const fakeAdapter = (
	opts: {
		initiate?: (body: any) => [number, any];
		complete?: (n: number) => [number, any];
	} = {}
) => {
	const calls: Call[] = [];
	let completes = 0;
	const fetchImpl = vi.fn(async (url: string, init: RequestInit) => {
		const body = init.body ? JSON.parse(String(init.body)) : undefined;
		calls.push({
			url,
			method: String(init.method),
			body,
			headers: init.headers as Record<string, string>
		});
		const json = (status: number, data: any) =>
			new Response(JSON.stringify(data), {
				status,
				headers: { 'Content-Type': 'application/json' }
			});
		if (url === CLOUDMR_UPLOAD_API && init.method === 'POST') {
			if (opts.initiate) return json(...opts.initiate(body));
			const n = Math.ceil(body.size / PART);
			return json(201, {
				uploadId: 'h'.repeat(32),
				name: body.name,
				size: body.size,
				partSize: PART,
				partUrls: Array.from(
					{ length: n },
					(_, i) => `https://b.s3.amazonaws.com/k?partNumber=${i + 1}&uploadId=u`
				)
			});
		}
		if (url.endsWith('/complete')) {
			completes++;
			if (opts.complete) return json(...opts.complete(completes));
			return json(200, {
				upload: {
					uploadId: 'h'.repeat(32),
					name: 'BrainSingleSliceSignal.dat',
					size: 0,
					state: 'finalized',
					app: 'MR Optimum',
					fileId: FILE_ID
				}
			});
		}
		if (init.method === 'DELETE') return json(200, { upload: { state: 'cancelled' } });
		if (url.endsWith('/attachments')) return json(200, { attached: [] });
		return json(404, { error: { code: 'not_found', message: 'Not found.' } });
	});
	return { calls, fetchImpl: fetchImpl as unknown as typeof fetch };
};

const okPut: PutPart = async (_url, body, onProgress) => {
	onProgress(body.size / 2);
	onProgress(body.size);
	return ETAG;
};

const deps = (fetchImpl: typeof fetch, extra: Record<string, unknown> = {}) => ({
	fetch: fetchImpl,
	putPart: okPut,
	md5: async () => '0123456789abcdef0123456789abcdef',
	sleep: async () => undefined,
	...extra
});

describe('isDatFile', () => {
	it('matches .dat case-insensitively and nothing else', () => {
		expect(isDatFile('BrainSingleSliceNoise.dat')).toBe(true);
		expect(isDatFile('SCAN.DAT')).toBe(true);
		expect(isDatFile('notes.txt')).toBe(false);
		expect(isDatFile('scan.dat.zip')).toBe(false);
		expect(isDatFile(undefined)).toBe(false);
	});
});

describe('uploadDatFile', () => {
	it('hashes, initiates, uploads every part and returns the finalized reference', async () => {
		const { calls, fetchImpl } = fakeAdapter();
		const progress: number[] = [];
		const putPart = vi.fn(okPut);
		const file = datFile(26_463_584);
		const result = await uploadDatFile(
			file,
			'owui-token',
			{ onProgress: (p) => progress.push(p.fraction) },
			deps(fetchImpl, { putPart })
		);

		expect(result).toEqual({
			uploadId: 'h'.repeat(32),
			fileId: FILE_ID,
			name: 'BrainSingleSliceSignal.dat',
			size: file.size,
			app: 'MR Optimum'
		});
		expect(calls[0].body).toEqual({
			name: 'BrainSingleSliceSignal.dat',
			size: 26_463_584,
			md5: '0123456789abcdef0123456789abcdef'
		});
		expect(calls[0].headers.Authorization).toBe('Bearer owui-token');
		expect(putPart).toHaveBeenCalledTimes(3);
		const sizes = putPart.mock.calls.map((c) => (c[1] as Blob).size).sort((a, b) => a - b);
		expect(sizes).toEqual([file.size - 2 * PART, PART, PART]);
		const complete = calls.find((c) => c.url.endsWith('/complete'))!;
		expect(complete.body.parts).toEqual([1, 2, 3].map((n) => ({ partNumber: n, etag: ETAG })));
		expect(progress[0]).toBe(0);
		expect(progress.at(-1)).toBe(1);
		expect([...progress].sort((a, b) => a - b)).toEqual(progress); // monotonic
	});

	it('never sends cookies and only talks to the same-origin adapter path', async () => {
		const { fetchImpl } = fakeAdapter();
		await uploadDatFile(datFile(10), 't', {}, deps(fetchImpl));
		for (const [url, init] of (fetchImpl as any).mock.calls) {
			expect(url.startsWith(CLOUDMR_UPLOAD_API)).toBe(true);
			expect(init.credentials).toBe('omit');
		}
	});

	it('refuses non-.dat and empty files without any request', async () => {
		const { fetchImpl } = fakeAdapter();
		await expect(uploadDatFile(datFile(10, 'a.txt'), 't', {}, deps(fetchImpl))).rejects.toThrow(
			CloudMRUploadError
		);
		await expect(uploadDatFile(datFile(0), 't', {}, deps(fetchImpl))).rejects.toMatchObject({
			code: 'invalid_size'
		});
		expect(fetchImpl).not.toHaveBeenCalled();
	});

	it('retries a failed part and then succeeds', async () => {
		const { fetchImpl } = fakeAdapter();
		let failures = 2;
		const putPart: PutPart = async (url, body, onProgress) => {
			if (url.includes('partNumber=2') && failures-- > 0) {
				onProgress(body.size / 3);
				throw new CloudMRUploadError('part_network', 'flaky');
			}
			return okPut(url, body, onProgress);
		};
		const progress: number[] = [];
		const result = await uploadDatFile(
			datFile(3 * PART),
			't',
			{ onProgress: (p) => progress.push(p.fraction) },
			deps(fetchImpl, { putPart })
		);
		expect(result.fileId).toBe(FILE_ID);
		expect([...progress].sort((a, b) => a - b)).toEqual(progress); // still monotonic
	});

	it('gives up after the retries, releases the upload and never completes it', async () => {
		const { calls, fetchImpl } = fakeAdapter();
		const putPart: PutPart = async () => {
			throw new CloudMRUploadError('part_failed', 'Uploading part failed (HTTP 403).');
		};
		await expect(
			uploadDatFile(datFile(PART + 1), 't', {}, deps(fetchImpl, { putPart, retries: 2 }))
		).rejects.toMatchObject({ code: 'part_failed' });
		await Promise.resolve();
		expect(calls.some((c) => c.method === 'DELETE')).toBe(true);
		expect(calls.some((c) => c.url.endsWith('/complete'))).toBe(false);
	});

	it('refuses a part answer without an ETag', async () => {
		const { fetchImpl } = fakeAdapter();
		const putPart: PutPart = async () => '';
		await expect(
			uploadDatFile(datFile(10), 't', {}, deps(fetchImpl, { putPart, retries: 0 }))
		).rejects.toMatchObject({ code: 'missing_etag' });
	});

	it('can be cancelled during the part uploads', async () => {
		const { calls, fetchImpl } = fakeAdapter();
		const controller = new AbortController();
		const putPart: PutPart = async (_u, body, onProgress, signal) => {
			onProgress(body.size / 2);
			controller.abort();
			if (signal?.aborted) throw new CloudMRUploadError('aborted', 'The upload was cancelled.');
			return ETAG;
		};
		await expect(
			uploadDatFile(
				datFile(2 * PART),
				't',
				{ signal: controller.signal },
				deps(fetchImpl, { putPart })
			)
		).rejects.toMatchObject({ code: 'aborted' });
		await Promise.resolve();
		expect(calls.some((c) => c.method === 'DELETE')).toBe(true);
		expect(calls.some((c) => c.url.endsWith('/complete'))).toBe(false);
	});

	it('passes the adapter error code, message and linking URL through', async () => {
		const { fetchImpl } = fakeAdapter({
			initiate: () => [
				403,
				{
					error: {
						code: 'cloudmr_auth_required',
						message: 'Connect your CloudMR account to upload .dat files.',
						linkUrl: 'http://localhost:8002/link/start?code=abc_DEF-123'
					}
				}
			]
		});
		const error = await uploadDatFile(datFile(10), 't', {}, deps(fetchImpl)).catch((e) => e);
		expect(error).toBeInstanceOf(CloudMRUploadError);
		expect(error.code).toBe('cloudmr_auth_required');
		expect(error.message).toBe('Connect your CloudMR account to upload .dat files.');
		expect(error.linkUrl).toBe('http://localhost:8002/link/start?code=abc_DEF-123');
	});

	it('drops a linking URL that is not the adapter linking page', async () => {
		const { fetchImpl } = fakeAdapter({
			initiate: () => [
				403,
				{ error: { code: 'cloudmr_auth_required', message: 'x', linkUrl: 'javascript:alert(1)' } }
			]
		});
		const error = await uploadDatFile(datFile(10), 't', {}, deps(fetchImpl)).catch((e) => e);
		expect(error.linkUrl).toBeUndefined();
	});

	it('refuses an initiate answer that does not match the file', async () => {
		const { fetchImpl } = fakeAdapter({
			initiate: () => [201, { uploadId: 'h', partSize: PART, partUrls: ['https://x', 'https://y'] }]
		});
		await expect(uploadDatFile(datFile(10), 't', {}, deps(fetchImpl))).rejects.toMatchObject({
			code: 'bad_response'
		});
	});

	it('retries a transient completion failure (completion is idempotent)', async () => {
		const { fetchImpl } = fakeAdapter({
			complete: (n) =>
				n === 1
					? [502, { error: { code: 'cloudmr_unavailable', message: 'down' } }]
					: [200, { upload: { state: 'finalized', fileId: FILE_ID, name: 'x.dat', size: 10 } }]
		});
		const result = await uploadDatFile(datFile(10), 't', {}, deps(fetchImpl));
		expect(result.fileId).toBe(FILE_ID);
	});

	it('does not retry a refused completion', async () => {
		const { calls, fetchImpl } = fakeAdapter({
			complete: () => [502, { error: { code: 'ownership_mismatch', message: 'not yours' } }]
		});
		await expect(uploadDatFile(datFile(10), 't', {}, deps(fetchImpl))).rejects.toMatchObject({
			code: 'ownership_mismatch'
		});
		expect(calls.filter((c) => c.url.endsWith('/complete'))).toHaveLength(1);
	});

	it('reports an unreachable adapter clearly', async () => {
		const fetchImpl = (async () => {
			throw new TypeError('Failed to fetch');
		}) as unknown as typeof fetch;
		await expect(uploadDatFile(datFile(10), 't', {}, deps(fetchImpl))).rejects.toMatchObject({
			code: 'network'
		});
	});
});

describe('attachments', () => {
	it('binds finished uploads to the message', async () => {
		const { calls, fetchImpl } = fakeAdapter();
		await attachCloudMRFiles('t', 'msg-1', ['a', 'b'], { fetch: fetchImpl });
		expect(calls[0]).toMatchObject({
			url: `${CLOUDMR_UPLOAD_API}/attachments`,
			method: 'POST',
			body: { messageId: 'msg-1', uploadIds: ['a', 'b'] }
		});
		await attachCloudMRFiles('t', 'msg-1', [], { fetch: fetchImpl });
		expect(calls).toHaveLength(1);
	});

	it('picks only finished CloudMR files from a message', () => {
		expect(
			cloudmrUploadIdsOf([
				{ type: 'cloudmr_file', status: 'uploaded', cloudmr: { uploadId: 'a' } },
				{ type: 'cloudmr_file', status: 'uploading', cloudmr: null },
				{ type: 'file', status: 'uploaded', id: 'owui-file' },
				null
			])
		).toEqual(['a']);
		expect(cloudmrUploadIdsOf(undefined)).toEqual([]);
	});
});

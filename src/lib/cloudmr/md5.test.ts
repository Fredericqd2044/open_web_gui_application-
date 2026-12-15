import { createHash, randomBytes } from 'node:crypto';
import { describe, expect, it } from 'vitest';
import { Md5, md5Blob, md5Hex } from './md5';

const nodeMd5 = (data: Uint8Array) => createHash('md5').update(data).digest('hex');
const text = (s: string) => new TextEncoder().encode(s);

describe('md5', () => {
	it('matches the RFC 1321 test suite', () => {
		const vectors: [string, string][] = [
			['', 'd41d8cd98f00b204e9800998ecf8427e'],
			['a', '0cc175b9c0f1b6a831c399e269772661'],
			['abc', '900150983cd24fb0d6963f7d28e17f72'],
			['message digest', 'f96b697d7cb7938d525a2f31aaf161d0'],
			['abcdefghijklmnopqrstuvwxyz', 'c3fcd3d76192e4007dfb496cca67e13b'],
			[
				'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789',
				'd174ab98d277d9f5a5611c2c9f419d9f'
			],
			[
				'12345678901234567890123456789012345678901234567890123456789012345678901234567890',
				'57edf4a22be3c955ac49da2e2107b67a'
			]
		];
		for (const [input, digest] of vectors) expect(md5Hex(text(input))).toBe(digest);
	});

	it('matches node:crypto around every padding boundary', () => {
		for (const n of [1, 55, 56, 57, 63, 64, 65, 119, 120, 121, 127, 128, 129, 1000, 4096]) {
			const data = randomBytes(n);
			expect(md5Hex(data)).toBe(nodeMd5(data));
		}
	});

	it('gives the same digest however the input is split', () => {
		const data = randomBytes(10_000);
		for (const step of [1, 7, 63, 64, 65, 999]) {
			const h = new Md5();
			for (let i = 0; i < data.length; i += step) h.update(data.subarray(i, i + step));
			expect(h.hex()).toBe(nodeMd5(data));
		}
	});

	it('refuses to be reused after the digest', () => {
		const h = new Md5().update(text('x'));
		h.hex();
		expect(() => h.update(text('y'))).toThrow();
		expect(() => h.hex()).toThrow();
	});

	it('hashes a Blob in slices with progress', async () => {
		const data = randomBytes(3 * 1024 * 1024 + 17);
		const seen: number[] = [];
		const digest = await md5Blob(new Blob([data]), {
			chunkSize: 1024 * 1024,
			onProgress: (f) => seen.push(f)
		});
		expect(digest).toBe(nodeMd5(data));
		expect(seen).toHaveLength(4);
		expect(seen.at(-1)).toBe(1);
		expect([...seen].sort((a, b) => a - b)).toEqual(seen);
	});

	it('stops when cancelled', async () => {
		const controller = new AbortController();
		controller.abort();
		await expect(
			md5Blob(new Blob([randomBytes(10)]), { signal: controller.signal })
		).rejects.toThrow(/cancelled/);
	});
});

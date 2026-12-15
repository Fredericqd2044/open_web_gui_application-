/**
 * Streaming MD5 (RFC 1321) for CloudMR uploads.
 *
 * CloudMR's POST /api/upload_initiate requires the file's MD5 (`filemd5`),
 * and Web Crypto has no MD5. Files are hashed in slices, so a large .dat file
 * is never read into memory at once. Not used for security, only as the
 * checksum CloudMR stores with the file.
 */

const SHIFTS = [
	7, 12, 17, 22, 7, 12, 17, 22, 7, 12, 17, 22, 7, 12, 17, 22, 5, 9, 14, 20, 5, 9, 14, 20, 5, 9, 14,
	20, 5, 9, 14, 20, 4, 11, 16, 23, 4, 11, 16, 23, 4, 11, 16, 23, 4, 11, 16, 23, 6, 10, 15, 21, 6,
	10, 15, 21, 6, 10, 15, 21, 6, 10, 15, 21
];

// K[i] = floor(|sin(i + 1)| * 2^32), as defined by RFC 1321.
const K = new Int32Array(64);
for (let i = 0; i < 64; i++) K[i] = Math.floor(Math.abs(Math.sin(i + 1)) * 4294967296) | 0;

export class Md5 {
	private state = new Int32Array([0x67452301, 0xefcdab89 | 0, 0x98badcfe | 0, 0x10325476]);
	private buffer = new Uint8Array(64);
	private buffered = 0;
	private length = 0; // bytes hashed so far
	private words = new Int32Array(16);
	private finished = false;

	update(data: Uint8Array): this {
		if (this.finished) throw new Error('MD5 already finalized');
		let offset = 0;
		this.length += data.length;
		if (this.buffered > 0) {
			const take = Math.min(64 - this.buffered, data.length);
			this.buffer.set(data.subarray(0, take), this.buffered);
			this.buffered += take;
			offset = take;
			if (this.buffered < 64) return this;
			this.block(this.buffer, 0);
			this.buffered = 0;
		}
		for (; offset + 64 <= data.length; offset += 64) this.block(data, offset);
		if (offset < data.length) {
			this.buffer.set(data.subarray(offset), 0);
			this.buffered = data.length - offset;
		}
		return this;
	}

	/** Lowercase hex digest. The hash cannot be updated afterwards. */
	hex(): string {
		if (this.finished) throw new Error('MD5 already finalized');
		const bits = this.length * 8;
		const padding = new Uint8Array((this.buffered < 56 ? 56 : 120) - this.buffered + 8);
		padding[0] = 0x80;
		const view = new DataView(padding.buffer);
		view.setUint32(padding.length - 8, bits >>> 0, true);
		view.setUint32(padding.length - 4, Math.floor(bits / 4294967296), true);
		this.length -= padding.length; // padding is not message data
		this.update(padding);
		this.finished = true;
		let out = '';
		for (let i = 0; i < 4; i++) {
			for (let b = 0; b < 4; b++) {
				out += ((this.state[i] >>> (8 * b)) & 0xff).toString(16).padStart(2, '0');
			}
		}
		return out;
	}

	private block(src: Uint8Array, offset: number): void {
		const m = this.words;
		for (let i = 0; i < 16; i++) {
			const j = offset + i * 4;
			m[i] = src[j] | (src[j + 1] << 8) | (src[j + 2] << 16) | (src[j + 3] << 24);
		}
		let a = this.state[0];
		let b = this.state[1];
		let c = this.state[2];
		let d = this.state[3];
		for (let i = 0; i < 64; i++) {
			let f: number;
			let g: number;
			if (i < 16) {
				f = (b & c) | (~b & d);
				g = i;
			} else if (i < 32) {
				f = (d & b) | (~d & c);
				g = (5 * i + 1) % 16;
			} else if (i < 48) {
				f = b ^ c ^ d;
				g = (3 * i + 5) % 16;
			} else {
				f = c ^ (b | ~d);
				g = (7 * i) % 16;
			}
			const sum = (a + f + K[i] + m[g]) | 0;
			const next = d;
			d = c;
			c = b;
			b = (b + ((sum << SHIFTS[i]) | (sum >>> (32 - SHIFTS[i])))) | 0;
			a = next;
		}
		this.state[0] = (this.state[0] + a) | 0;
		this.state[1] = (this.state[1] + b) | 0;
		this.state[2] = (this.state[2] + c) | 0;
		this.state[3] = (this.state[3] + d) | 0;
	}
}

export const md5Hex = (data: Uint8Array): string => new Md5().update(data).hex();

const abortError = () => new DOMException('The upload was cancelled.', 'AbortError');

/** MD5 of a File/Blob, read in slices. `onProgress` gets 0..1. */
export const md5Blob = async (
	blob: Blob,
	{
		chunkSize = 4 * 1024 * 1024,
		onProgress,
		signal
	}: { chunkSize?: number; onProgress?: (fraction: number) => void; signal?: AbortSignal } = {}
): Promise<string> => {
	const hash = new Md5();
	for (let start = 0; start < blob.size; start += chunkSize) {
		if (signal?.aborted) throw abortError();
		const chunk = new Uint8Array(await blob.slice(start, start + chunkSize).arrayBuffer());
		hash.update(chunk);
		onProgress?.(Math.min(1, (start + chunk.length) / blob.size));
	}
	if (signal?.aborted) throw abortError();
	return hash.hex();
};

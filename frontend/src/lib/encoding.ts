// Parse Accept-Encoding with q-values; q=0 means "not acceptable".
export function pickEncoding(header: string): "br" | "gzip" | null {
	const q: Record<string, number> = {}
	for (const part of header.split(",")) {
		const [name, ...params] = part.trim().toLowerCase().split(";")
		if (!name) continue
		let val = 1
		for (const prm of params) {
			const m = /^\s*q\s*=\s*([0-9.]+)\s*$/.exec(prm)
			if (m) val = Number.parseFloat(m[1])
		}
		q[name] = Number.isNaN(val) ? 0 : val
	}
	const star = q["*"] ?? 0
	const br = q.br ?? star
	const gz = q.gzip ?? star
	if (br > 0 && br >= gz) return "br"
	if (gz > 0) return "gzip"
	return null
}

import { describe, expect, it } from "vitest"
import { pickEncoding } from "./encoding"

describe("pickEncoding", () => {
	it("prefers br, falls back to gzip, else null", () => {
		expect(pickEncoding("gzip, br")).toBe("br")
		expect(pickEncoding("gzip")).toBe("gzip")
		expect(pickEncoding("identity")).toBeNull()
		expect(pickEncoding("")).toBeNull()
	})
	it("honors q=0", () => {
		expect(pickEncoding("br;q=0, gzip")).toBe("gzip")
		expect(pickEncoding("br;q=0, gzip;q=0")).toBeNull()
		expect(pickEncoding("gzip;q=0.5, br;q=0.8")).toBe("br")
		expect(pickEncoding("gzip;q=0.9, br;q=0.2")).toBe("gzip")
	})
	it("handles wildcard", () => {
		expect(pickEncoding("*")).toBe("br")
		expect(pickEncoding("*;q=0")).toBeNull()
		expect(pickEncoding("br;q=0, *")).toBe("gzip")
	})
})

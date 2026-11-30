import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import * as fs from "node:fs";
import * as path from "node:path";
import { describe, it } from "node:test";
import { fileURLToPath } from "node:url";

const REPO_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..");

const SCAN_DIRS = ["src", "tests", "python", "bin", "schema", "skills", ".github"];
const SCAN_ROOT_FILES = [
	"package.json",
	"tsconfig.json",
	"pyproject.toml",
	".npmignore",
	"README.md",
	"CHANGELOG.md",
	"LICENSE",
];

function collectFiles(dirPath: string, out: string[]): void {
	if (!fs.existsSync(dirPath)) return;
	for (const entry of fs.readdirSync(dirPath, { withFileTypes: true })) {
		if (
			entry.name === "node_modules" ||
			entry.name === ".venv" ||
			entry.name === "__pycache__" ||
			entry.name === ".pytest_cache" ||
			entry.name === ".ruff_cache"
		) {
			continue;
		}
		const full = path.join(dirPath, entry.name);
		if (entry.isDirectory()) {
			collectFiles(full, out);
		} else if (entry.isFile()) {
			out.push(full);
		}
	}
}

function isGitIgnored(relPath: string): boolean {
	try {
		execFileSync("git", ["-C", REPO_ROOT, "check-ignore", "-q", "--no-index", relPath], {
			stdio: "ignore",
		});
		return true;
	} catch {
		return false;
	}
}

describe("repository hygiene and packaging invariants", () => {
	it("contains zero hardcoded user home paths and zero ts-nocheck pragmas", () => {
		const files: string[] = [];
		for (const dir of SCAN_DIRS) {
			collectFiles(path.join(REPO_ROOT, dir), files);
		}
		for (const rootFile of SCAN_ROOT_FILES) {
			const full = path.join(REPO_ROOT, rootFile);
			if (fs.existsSync(full)) files.push(full);
		}

		// Construct patterns dynamically so this test file does not match itself.
		const forbiddenHomePrefix = `/${"home"}/`;
		const forbiddenMacPrefix = `/${"Users"}/`;
		const forbiddenTsNoCheck = `@${"ts-nocheck"}`;

		const violations: string[] = [];
		for (const filePath of files) {
			const rel = path.relative(REPO_ROOT, filePath);
			const content = fs.readFileSync(filePath, "utf-8");
			if (content.includes(forbiddenHomePrefix)) {
				violations.push(`${rel}: contains hardcoded ${forbiddenHomePrefix}`);
			}
			if (content.includes(forbiddenMacPrefix)) {
				violations.push(`${rel}: contains hardcoded ${forbiddenMacPrefix}`);
			}
			if (
				(rel.startsWith("src/") || rel.startsWith("tests/ts/")) &&
				content.includes(forbiddenTsNoCheck)
			) {
				violations.push(`${rel}: contains ${forbiddenTsNoCheck}`);
			}
		}

		assert.deepEqual(violations, []);
	});

	it("validates package.json Pi package metadata and dependency hygiene", () => {
		const pkgPath = path.join(REPO_ROOT, "package.json");
		const pkg = JSON.parse(fs.readFileSync(pkgPath, "utf-8")) as {
			name?: string;
			type?: string;
			keywords?: string[];
			dependencies?: Record<string, string>;
			pi?: { extensions?: string[]; skills?: string[] };
			bin?: Record<string, string>;
		};

		assert.equal(pkg.name, "pi-modal-sandbox");
		assert.equal(pkg.type, "module");
		assert.ok(Array.isArray(pkg.keywords) && pkg.keywords.includes("pi-package"));

		// Runtime dependencies must stay empty (host Pi packages belong in optional peerDependencies).
		const depKeys = Object.keys(pkg.dependencies ?? {});
		assert.deepEqual(depKeys, []);

		assert.ok(pkg.pi?.extensions?.includes("./src/index.ts"));
		assert.ok(pkg.pi?.skills?.includes("./skills"));
		assert.equal(pkg.bin?.["pi-modal-bridge"], "./bin/pi-modal-bridge");
		assert.equal(pkg.bin?.["pi-modal-worker"], "./bin/pi-modal-worker");
	});

	it("validates schema/modal.schema.json parses as valid JSON Schema", () => {
		const schemaPath = path.join(REPO_ROOT, "schema", "modal.schema.json");
		assert.ok(fs.existsSync(schemaPath), `Missing schema file at ${schemaPath}`);
		const schema = JSON.parse(fs.readFileSync(schemaPath, "utf-8")) as {
			$schema?: string;
			type?: string;
			properties?: Record<string, unknown>;
		};
		assert.equal(schema.type, "object");
		assert.ok(schema.properties && typeof schema.properties === "object");
		assert.ok("cpu" in schema.properties);
		assert.ok("memoryMb" in schema.properties);
		assert.ok("ports" in schema.properties);
		assert.ok("volumes" in schema.properties);
	});

	it("verifies .gitignore blocks plan/handoff/secrets while allowing public assets", () => {
		const mustBlock = [
			"PLAN.md",
			"HANDOFF.md",
			"implementation_plan.md",
			"walkthrough.md",
			".env",
			".env.local",
			"auth.json",
			"my-secret.txt",
			".pi/modal.json",
		];
		for (const rel of mustBlock) {
			assert.equal(isGitIgnored(rel), true, `Expected .gitignore to block "${rel}"`);
		}

		const mustAllow = [
			".env.example",
			"bin/pi-modal-bridge",
			"schema/modal.schema.json",
		];
		for (const rel of mustAllow) {
			assert.equal(isGitIgnored(rel), false, `Expected .gitignore to allow "${rel}"`);
		}
	});

	it("packs a clean npm tarball with zero __pycache__, .pyc, tests, or secrets", () => {
		const raw = execFileSync("npm", ["pack", "--dry-run", "--json"], {
			cwd: REPO_ROOT,
			encoding: "utf-8",
		});
		const parsed = JSON.parse(raw) as Array<{ files?: Array<{ path: string }> }>;
		const files = (parsed[0]?.files ?? []).map((entry) => entry.path);
		assert.ok(files.length > 0, "Expected npm pack --dry-run to list files");

		const mustInclude = [
			"src/index.ts",
			"python/pi_modal_core.py",
			"bin/pi-modal-bridge",
			"bin/pi-modal-worker",
			"schema/modal.schema.json",
			"skills/modal/SKILL.md",
		];
		for (const required of mustInclude) {
			assert.ok(files.includes(required), `Expected npm tarball to include "${required}"`);
		}

		const forbidden = files.filter((p) =>
			/__pycache__|\.py[cod]$|^tests\/|^\.github\/|^\.env|PLAN|HANDOFF/i.test(p),
		);
		assert.deepEqual(forbidden, []);
	});
});

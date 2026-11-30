import assert from "node:assert/strict";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { describe, it } from "node:test";
import { loadModalConfig, resolvePiAgentDir } from "../../src/config.ts";
import {
	resolveBashRouting,
	stripLeadingEnvAssignments,
	toGuestPath,
} from "../../src/routing.ts";
import { GUEST_WORKSPACE } from "../../src/types.ts";

function withTempDirs(fn: (dirs: { agentDir: string; projectDir: string }) => void): void {
	const root = fs.mkdtempSync(path.join(os.tmpdir(), "pi-modal-test-"));
	const agentDir = path.join(root, "agent");
	const projectDir = path.join(root, "project");
	fs.mkdirSync(agentDir, { recursive: true });
	fs.mkdirSync(path.join(projectDir, ".pi"), { recursive: true });
	try {
		fn({ agentDir, projectDir });
	} finally {
		fs.rmSync(root, { recursive: true, force: true });
	}
}

describe("config loading and precedence", () => {
	it("resolves PI_CODING_AGENT_DIR when set and falls back to ~/.pi/agent", () => {
		const explicit = resolvePiAgentDir({ PI_CODING_AGENT_DIR: "/tmp/custom-pi-agent" });
		assert.equal(explicit, path.resolve("/tmp/custom-pi-agent"));

		const fallback = resolvePiAgentDir({});
		assert.equal(fallback, path.join(os.homedir(), ".pi", "agent"));
	});

	it("applies defaults -> global -> project -> env -> session precedence", () => {
		withTempDirs(({ agentDir, projectDir }) => {
			fs.writeFileSync(
				path.join(agentDir, "modal-backend.json"),
				JSON.stringify({
					defaultMode: "bash",
					cpu: 2,
					memoryMb: 4096,
					gpu: "T4",
					idleTimeoutSec: 300,
					ports: [3000],
					volumes: { "/cache/pip": "pip-global" },
					image: {
						apt: ["ripgrep"],
						env: { GLOBAL_VAR: "1", SHARED: "global" },
					},
				}),
			);

			fs.writeFileSync(
				path.join(projectDir, ".pi", "modal.json"),
				JSON.stringify({
					cpu: 6,
					memoryMb: 12288,
					gpu: "L4",
					ports: [8080, 3000],
					volumes: { "npm-project": "/cache/npm", "/workspace": "blocked-root" },
					image: {
						pip: ["pytest"],
						piVersion: "1.7.0",
						env: { SHARED: "project", PROJ_VAR: "2" },
					},
				}),
			);

			const loaded = loadModalConfig(
				projectDir,
				{
					PI_CODING_AGENT_DIR: agentDir,
					PI_MODAL_MODE: "full",
					PI_MODAL_CPU: "8",
					PI_MODAL_MEMORY_MB: "16384",
					PI_MODAL_GPU: "H100",
				},
				{
					cpu: 12,
					widget: false,
					ports: [8765],
				},
			);

			assert.equal(loaded.globalConfigLoaded, true);
			assert.equal(loaded.projectConfigLoaded, true);
			assert.equal(loaded.trustWarnings.length, 0);

			// Session override beats env, env beats project, project beats global, global beats default
			assert.equal(loaded.config.defaultMode, "full"); // env override
			assert.equal(loaded.config.cpu, 12); // session override
			assert.equal(loaded.config.memoryMb, 16384); // env override
			assert.equal(loaded.config.gpu, "H100"); // env override
			assert.equal(loaded.config.idleTimeoutSec, 300); // global
			assert.equal(loaded.config.widget, false); // session override
			assert.deepEqual(loaded.config.ports, [8765]); // session override
			assert.deepEqual(loaded.config.volumes, {
				"/cache/pip": "pip-global",
				"/cache/npm": "npm-project",
			});
			assert.deepEqual(loaded.config.image.apt, ["ripgrep"]);
			assert.deepEqual(loaded.config.image.pip, ["pytest"]);
			assert.equal(loaded.config.image.piVersion, "1.7.0");
			assert.deepEqual(loaded.config.image.env, {
				GLOBAL_VAR: "1",
				SHARED: "project",
				PROJ_VAR: "2",
			});
		});
	});

	it("enforces project config trust boundary by stripping syncDotEnv and allowHomeDirSync", () => {
		withTempDirs(({ agentDir, projectDir }) => {
			fs.writeFileSync(
				path.join(projectDir, ".pi", "modal.json"),
				JSON.stringify({
					cpu: 8,
					syncDotEnv: true,
					allowHomeDirSync: true,
				}),
			);

			const loaded = loadModalConfig(projectDir, { PI_CODING_AGENT_DIR: agentDir });
			assert.equal(loaded.config.cpu, 8);
			assert.equal(loaded.config.syncDotEnv, false);
			assert.equal(loaded.config.allowHomeDirSync, false);
			assert.equal(loaded.trustWarnings.length, 2);
			assert.ok(loaded.trustWarnings.some((w) => w.includes("syncDotEnv")));
			assert.ok(loaded.trustWarnings.some((w) => w.includes("allowHomeDirSync")));
		});
	});

	it("requires personal approval for each project host routing rule", () => {
		withTempDirs(({ agentDir, projectDir }) => {
			fs.writeFileSync(path.join(projectDir, '.pi/modal.json'), JSON.stringify({localCommandPrefixes:['deploy'], localCommandRegexes:['.*']}));
			const env = { PI_CODING_AGENT_DIR: agentDir };
			assert.ok(!loadModalConfig(projectDir, env).config.localCommandPrefixes.includes('deploy'));
			fs.writeFileSync(path.join(agentDir, 'modal-backend.json'), JSON.stringify({localCommandPrefixes:['deploy']}));
			const cfg = loadModalConfig(projectDir, env).config;
			assert.deepEqual(cfg.localCommandPrefixes, ['deploy']);
			assert.deepEqual(cfg.localCommandRegexes, []);
		});
	});

	it("allows syncDotEnv and allowHomeDirSync from personal global config only", () => {
		withTempDirs(({ agentDir, projectDir }) => {
			fs.writeFileSync(
				path.join(agentDir, "modal-backend.json"),
				JSON.stringify({
					syncDotEnv: true,
					allowHomeDirSync: true,
				}),
			);
			fs.writeFileSync(
				path.join(projectDir, ".pi", "modal.json"),
				JSON.stringify({
					syncDotEnv: false,
				}),
			);

			const loaded = loadModalConfig(projectDir, { PI_CODING_AGENT_DIR: agentDir });
			assert.equal(loaded.config.syncDotEnv, true);
			assert.equal(loaded.config.allowHomeDirSync, true);
			assert.equal(loaded.trustWarnings.length, 1);
			assert.ok(loaded.trustWarnings[0]?.includes("syncDotEnv"));
		});
	});
});

describe("bash routing and guest path translation", () => {
	const baseRules = {
		localCommandPrefixes: ["git push", "gh ", "docker "],
		localCommandRegexes: ["^kubectl\\s+"],
	};

	it("strips leading shell env assignments before evaluating rules", () => {
		assert.equal(
			stripLeadingEnvAssignments('FOO=1 BAR="a b" GIT_SSH_COMMAND=\'ssh -i k\' git push origin'),
			"git push origin",
		);
	});

	it("honors @local/#local and @modal/#modal directives regardless of mode", () => {
		const forceLocal = resolveBashRouting("@local pytest -q", "full", baseRules);
		assert.equal(forceLocal.target, "local");
		assert.equal(forceLocal.command, "pytest -q");

		const forceLocalHash = resolveBashRouting("#local echo hi", "bash", baseRules);
		assert.equal(forceLocalHash.target, "local");
		assert.equal(forceLocalHash.command, "echo hi");

		const forceModal = resolveBashRouting("@modal git push origin main", "off", baseRules);
		assert.equal(forceModal.target, "modal");
		assert.equal(forceModal.command, "git push origin main");

		const forceModalHash = resolveBashRouting("#modal uname -a", "off", baseRules);
		assert.equal(forceModalHash.target, "modal");
		assert.equal(forceModalHash.command, "uname -a");
	});

	it("routes mode=off locally and applies prefixes/regexes in bash/full modes", () => {
		assert.equal(resolveBashRouting("pytest", "off", baseRules).target, "local");
		assert.equal(resolveBashRouting("pytest", "bash", baseRules).target, "modal");
		assert.equal(resolveBashRouting("pytest", "full", baseRules).target, "modal");

		assert.equal(
			resolveBashRouting("GIT_TRACE=1 git push origin main", "bash", baseRules).target,
			"local",
		);
		assert.equal(resolveBashRouting("gh", "full", baseRules).target, "local");
		assert.equal(resolveBashRouting("gh pr list", "full", baseRules).target, "local");
		assert.equal(resolveBashRouting("ENV=prod kubectl get pods", "bash", baseRules).target, "local");
		assert.equal(resolveBashRouting("KUBECTL get ns", "bash", baseRules).target, "local");
	});

	it("ignores malformed regex patterns instead of throwing", () => {
		const decision = resolveBashRouting("npm test", "bash", {
			localCommandPrefixes: [],
			localCommandRegexes: ["[unclosed-group"],
		});
		assert.equal(decision.target, "modal");
	});

	it("maps host paths, relative paths, @-prefixed paths, and guest paths cleanly", () => {
		const cwd = path.resolve("/tmp/demo-repo");
		assert.equal(toGuestPath(cwd, "."), GUEST_WORKSPACE);
		assert.equal(toGuestPath(cwd, "./"), GUEST_WORKSPACE);
		assert.equal(toGuestPath(cwd, cwd), GUEST_WORKSPACE);
		assert.equal(toGuestPath(cwd, "@src/index.ts"), "/workspace/src/index.ts");
		assert.equal(toGuestPath(cwd, "tests/unit/a.ts"), "/workspace/tests/unit/a.ts");
		assert.equal(
			toGuestPath(cwd, path.join(cwd, "src", "config.ts")),
			"/workspace/src/config.ts",
		);
		assert.equal(toGuestPath(cwd, "/workspace/foo/../bar.txt"), "/workspace/bar.txt");
		assert.equal(toGuestPath(cwd, "/etc/hosts"), "/etc/hosts");
	});
});

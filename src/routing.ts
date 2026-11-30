import * as path from "node:path";
import { GUEST_WORKSPACE, type ModalConfig, type ModalMode, type RoutingDecision } from "./types.ts";

export function stripLeadingEnvAssignments(cmd: string): string {
	let rest = cmd.trimStart();
	const assignRe = /^[A-Za-z_][A-Za-z0-9_]*=(?:"(?:\\.|[^"\\])*"|'(?:[^'])*'|[^\s]*)\s+/;
	while (true) {
		const match = assignRe.exec(rest);
		if (!match) break;
		rest = rest.slice(match[0].length).trimStart();
	}
	return rest;
}

export function resolveBashRouting(
	rawCommand: string,
	mode: ModalMode,
	config: Pick<ModalConfig, "localCommandPrefixes" | "localCommandRegexes">,
): RoutingDecision {
	const trimmed = rawCommand.trimStart();

	const localDirective = /^(?:@local|#local)(?:\s+|$)/i.exec(trimmed);
	if (localDirective) {
		return {
			target: "local",
			command: trimmed.slice(localDirective[0].length),
			reason: "directive @local",
		};
	}

	const modalDirective = /^(?:@modal|#modal)(?:\s+|$)/i.exec(trimmed);
	if (modalDirective) {
		return {
			target: "modal",
			command: trimmed.slice(modalDirective[0].length),
			reason: "directive @modal",
		};
	}

	if (mode === "off") {
		return { target: "local", command: rawCommand, reason: "mode=off" };
	}

	const effective = stripLeadingEnvAssignments(trimmed);

	for (const prefix of config.localCommandPrefixes) {
		if (!prefix) continue;
		if (effective.startsWith(prefix) || effective === prefix.trim()) {
			return {
				target: "local",
				command: rawCommand,
				reason: `local prefix "${prefix.trim()}"`,
			};
		}
	}

	for (const pattern of config.localCommandRegexes) {
		if (!pattern) continue;
		try {
			const re = new RegExp(pattern, "i");
			if (re.test(effective) || re.test(trimmed)) {
				return {
					target: "local",
					command: rawCommand,
					reason: `local regex /${pattern}/`,
				};
			}
		} catch {
			// Ignore invalid user-supplied regex rather than crashing tool execution.
		}
	}

	return { target: "modal", command: rawCommand, reason: `mode=${mode}` };
}

export function toGuestPath(localCwd: string, inputPath: string): string {
	const cleaned = inputPath.replace(/^@/, "").trim();
	if (!cleaned || cleaned === "." || cleaned === "./") {
		return GUEST_WORKSPACE;
	}

	if (cleaned === GUEST_WORKSPACE || cleaned.startsWith(`${GUEST_WORKSPACE}/`)) {
		return path.posix.normalize(cleaned);
	}

	if (path.isAbsolute(cleaned)) {
		const resolvedRoot = path.resolve(localCwd);
		const resolvedTarget = path.resolve(cleaned);
		const rel = path.relative(resolvedRoot, resolvedTarget);
		if (rel === "") {
			return GUEST_WORKSPACE;
		}
		if (!rel.startsWith("..") && !path.isAbsolute(rel)) {
			const posixRel = rel.split(path.sep).join("/");
			return path.posix.join(GUEST_WORKSPACE, posixRel);
		}
		return path.posix.normalize(cleaned.split(path.sep).join("/"));
	}

	const posixInput = cleaned.split(path.sep).join("/");
	return path.posix.resolve(GUEST_WORKSPACE, posixInput);
}

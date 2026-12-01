import * as path from "node:path";
import { GUEST_WORKSPACE, type ModalConfig, type ModalMode, type RoutingDecision } from "./types.ts";

export interface BashRoutingOptions {
	allowLocalDirective?: boolean;
}

const MAX_REGEX_PATTERN_LENGTH = 256;
const MAX_REGEX_CACHE_SIZE = 128;

// Shell chaining, backgrounding, pipeline, command-substitution, process-substitution, and newline operators.
// Matches both `&&` and standalone `&` while permitting FD redirections like `2>&1`, `<&0`, `&>`.
const SHELL_COMPOUND_OPERATOR_RE = /(?:;|(?<![<>])&(?!>)|\|\||\||`|\$\(|<\(|>\(|\r|\n)/;

const compiledRegexCache = new Map<string, RegExp | null>();

export function hasShellCompoundOperator(command: string): boolean {
	return SHELL_COMPOUND_OPERATOR_RE.test(command);
}

/**
 * Reject overly long regexes and nested repeating quantifiers (e.g. `(a+)+`, `(\w+\s*)+`)
 * that can trigger catastrophic backtracking (ReDoS).
 */
export function isSafeRegexPattern(pattern: string): boolean {
	if (!pattern || pattern.length > MAX_REGEX_PATTERN_LENGTH) {
		return false;
	}

	const groupStack: Array<{ hasRepeater: boolean }> = [];
	let inCharClass = false;

	const parseBraceQuantifier = (startIdx: number): { endIdx: number; repeating: boolean } | null => {
		if (pattern[startIdx] !== "{") return null;
		const closeIdx = pattern.indexOf("}", startIdx + 1);
		if (closeIdx === -1) return null;
		const body = pattern.slice(startIdx + 1, closeIdx);
		const match = /^(\d+)(?:,(\d*))?$/.exec(body);
		if (!match) return null;
		const min = Number(match[1]);
		const maxRaw = match[2];
		const repeating =
			maxRaw === undefined ? min > 1 : maxRaw === "" ? true : Number(maxRaw) > 1;
		return { endIdx: closeIdx, repeating };
	};

	for (let i = 0; i < pattern.length; i++) {
		const ch = pattern[i]!;
		if (ch === "\\") {
			i++;
			continue;
		}
		if (inCharClass) {
			if (ch === "]") inCharClass = false;
			continue;
		}
		if (ch === "[") {
			inCharClass = true;
			continue;
		}
		if (ch === "(") {
			groupStack.push({ hasRepeater: false });
			continue;
		}
		if (ch === ")") {
			const closed = groupStack.pop();
			if (!closed) continue;

			const next = pattern[i + 1];
			let outerRepeating = false;
			if (next === "+" || next === "*") {
				outerRepeating = true;
				i++;
			} else if (next === "{") {
				const brace = parseBraceQuantifier(i + 1);
				if (brace) {
					outerRepeating = brace.repeating;
					i = brace.endIdx;
				}
			}

			if (outerRepeating && closed.hasRepeater) {
				return false;
			}
			if ((outerRepeating || closed.hasRepeater) && groupStack.length > 0) {
				groupStack[groupStack.length - 1]!.hasRepeater = true;
			}
			continue;
		}

		if (ch === "+" || ch === "*") {
			if (groupStack.length > 0) {
				groupStack[groupStack.length - 1]!.hasRepeater = true;
			}
			continue;
		}

		if (ch === "{") {
			const brace = parseBraceQuantifier(i);
			if (brace) {
				if (brace.repeating && groupStack.length > 0) {
					groupStack[groupStack.length - 1]!.hasRepeater = true;
				}
				i = brace.endIdx;
			}
		}
	}

	return true;
}

function getCachedSafeRegex(pattern: string): RegExp | null {
	if (compiledRegexCache.has(pattern)) {
		return compiledRegexCache.get(pattern) ?? null;
	}

	let compiled: RegExp | null = null;
	if (isSafeRegexPattern(pattern)) {
		try {
			compiled = new RegExp(pattern, "i");
		} catch {
			compiled = null;
		}
	}

	if (compiledRegexCache.size >= MAX_REGEX_CACHE_SIZE) {
		const oldestKey = compiledRegexCache.keys().next().value;
		if (oldestKey !== undefined) {
			compiledRegexCache.delete(oldestKey);
		}
	}
	compiledRegexCache.set(pattern, compiled);
	return compiled;
}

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
	options?: BashRoutingOptions,
): RoutingDecision {
	const trimmed = rawCommand.trimStart();
	const allowLocalDirective = options?.allowLocalDirective === true;

	const localDirective = /^(?:@local|#local)(?:\s+|$)/i.exec(trimmed);
	if (localDirective) {
		if (allowLocalDirective) {
			return {
				target: "local",
				command: trimmed.slice(localDirective[0].length),
				reason: "directive @local",
			};
		}
		if (mode === "off") {
			return { target: "local", command: rawCommand, reason: "mode=off" };
		}
		return {
			target: "modal",
			command: rawCommand,
			reason: "directive @local blocked",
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

	if (!hasShellCompoundOperator(trimmed)) {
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
	}

	for (const pattern of config.localCommandRegexes) {
		if (!pattern) continue;
		const re = getCachedSafeRegex(pattern);
		if (!re) continue;
		if (re.test(effective) || re.test(trimmed)) {
			return {
				target: "local",
				command: rawCommand,
				reason: `local regex /${pattern}/`,
			};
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
		if (rel !== ".." && !rel.startsWith("../") && !rel.startsWith("..\\") && !path.isAbsolute(rel)) {
			const posixRel = rel.split(path.sep).join("/");
			return path.posix.join(GUEST_WORKSPACE, posixRel);
		}
		return path.posix.normalize(cleaned.split(path.sep).join("/"));
	}

	const posixInput = cleaned.split(path.sep).join("/");
	return path.posix.resolve(GUEST_WORKSPACE, posixInput);
}

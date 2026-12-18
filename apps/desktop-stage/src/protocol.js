"use strict";

const crypto = require("node:crypto");
const fs = require("node:fs");
const path = require("node:path");

const PROTOCOL_SCHEMA_PATH = path.resolve(
  __dirname,
  "..",
  "..",
  "..",
  "protocol",
  "lingpaw-protocol.v1.json"
);

const PROTOCOL_SCHEMA = JSON.parse(
  fs.readFileSync(PROTOCOL_SCHEMA_PATH, "utf8")
);

const PROTOCOL_VERSION = PROTOCOL_SCHEMA.properties.version.const;
const HEX64_RE = /^[0-9a-f]{64}$/;

class ProtocolValidationError extends Error {
  constructor(message, errors = []) {
    super(message);
    this.name = "ProtocolValidationError";
    this.errors = errors;
  }
}

function isPlainObject(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function matchesSingleType(value, expectedType) {
  switch (expectedType) {
    case "object":
      return isPlainObject(value);
    case "string":
      return typeof value === "string";
    case "integer":
      return typeof value === "number" && Number.isInteger(value);
    case "number":
      return typeof value === "number" && Number.isFinite(value);
    case "boolean":
      return typeof value === "boolean";
    case "null":
      return value === null;
    case "array":
      return Array.isArray(value);
    default:
      return false;
  }
}

function resolveRef(rootSchema, ref) {
  if (typeof ref !== "string" || !ref.startsWith("#/")) {
    throw new Error(`Unsupported $ref in protocol schema: ${ref}`);
  }
  const parts = ref.slice(2).split("/");
  let target = rootSchema;
  for (const part of parts) {
    if (!isPlainObject(target) || !(part in target)) {
      throw new Error(`Unresolvable $ref in protocol schema: ${ref}`);
    }
    target = target[part];
  }
  return target;
}

function validateNode(value, schema, rootSchema, pointer, errors) {
  if (schema.$ref) {
    const resolved = resolveRef(rootSchema, schema.$ref);
    validateNode(value, resolved, rootSchema, pointer, errors);
    return;
  }

  if (schema.type !== undefined) {
    const allowedTypes = Array.isArray(schema.type)
      ? schema.type
      : [schema.type];
    const matched = allowedTypes.some((t) => matchesSingleType(value, t));
    if (!matched) {
      errors.push(`${pointer}: expected type ${allowedTypes.join("|")}`);
      return;
    }
  }

  if (schema.const !== undefined && value !== schema.const) {
    errors.push(`${pointer}: must equal ${JSON.stringify(schema.const)}`);
  }

  if (Array.isArray(schema.enum) && !schema.enum.includes(value)) {
    errors.push(
      `${pointer}: must be one of ${JSON.stringify(schema.enum)}`
    );
  }

  if (typeof value === "string") {
    const charLength = Array.from(value).length;
    if (schema.minLength !== undefined && charLength < schema.minLength) {
      errors.push(`${pointer}: length must be >= ${schema.minLength}`);
    }
    if (schema.maxLength !== undefined && charLength > schema.maxLength) {
      errors.push(`${pointer}: length must be <= ${schema.maxLength}`);
    }
    if (schema.pattern !== undefined) {
      const re = new RegExp(schema.pattern);
      if (!re.test(value)) {
        errors.push(`${pointer}: must match pattern ${schema.pattern}`);
      }
    }
  }

  if (typeof value === "number") {
    if (schema.minimum !== undefined && value < schema.minimum) {
      errors.push(`${pointer}: must be >= ${schema.minimum}`);
    }
    if (schema.maximum !== undefined && value > schema.maximum) {
      errors.push(`${pointer}: must be <= ${schema.maximum}`);
    }
  }

  if (isPlainObject(value)) {
    const props = schema.properties || {};

    if (Array.isArray(schema.required)) {
      for (const reqKey of schema.required) {
        if (!Object.prototype.hasOwnProperty.call(value, reqKey)) {
          errors.push(`${pointer}: missing required property "${reqKey}"`);
        }
      }
    }

    if (schema.additionalProperties === false) {
      for (const key of Object.keys(value)) {
        if (!Object.prototype.hasOwnProperty.call(props, key)) {
          errors.push(`${pointer}: unexpected property "${key}"`);
        }
      }
    }

    for (const [key, propSchema] of Object.entries(props)) {
      if (Object.prototype.hasOwnProperty.call(value, key)) {
        validateNode(
          value[key],
          propSchema,
          rootSchema,
          `${pointer}.${key}`,
          errors
        );
      }
    }
  }

  if (Array.isArray(schema.oneOf)) {
    let matches = 0;
    const branchErrors = [];
    for (const branch of schema.oneOf) {
      const subErrors = [];
      validateNode(value, branch, rootSchema, pointer, subErrors);
      if (subErrors.length === 0) {
        matches += 1;
      } else {
        branchErrors.push(subErrors);
      }
    }
    if (matches !== 1) {
      if (matches === 0 && isPlainObject(value) && typeof value.type === "string") {
        const matchingBranch = schema.oneOf.find(
          (b) => b.properties && b.properties.type && b.properties.type.const === value.type
        );
        if (matchingBranch) {
          validateNode(value, matchingBranch, rootSchema, pointer, errors);
          return;
        }
      }
      errors.push(`${pointer}: must match exactly one oneOf branch (matched ${matches})`);
    }
  }
}

function validateMessage(message) {
  const errors = [];
  validateNode(message, PROTOCOL_SCHEMA, PROTOCOL_SCHEMA, "$", errors);
  return { valid: errors.length === 0, errors };
}

function assertValidMessage(message) {
  const result = validateMessage(message);
  if (!result.valid) {
    throw new ProtocolValidationError(
      `Invalid LingPaw protocol message: ${result.errors.join("; ")}`,
      result.errors
    );
  }
  return message;
}

function assertValidToken(token) {
  if (typeof token !== "string" || token.length === 0) {
    throw new TypeError("owner token must be a non-empty string");
  }
}

function assertNonNegativeInt(value, name) {
  if (typeof value !== "number" || !Number.isInteger(value) || value < 0) {
    throw new TypeError(`${name} must be a non-negative integer`);
  }
}

function hmacSha256Hex(token, message) {
  assertValidToken(token);
  return crypto
    .createHmac("sha256", Buffer.from(token, "utf8"))
    .update(message, "utf8")
    .digest("hex");
}

function constantTimeHexEqual(expectedHex, candidateHex) {
  if (typeof candidateHex !== "string" || !HEX64_RE.test(candidateHex)) {
    return false;
  }
  const expectedBuf = Buffer.from(expectedHex, "ascii");
  const candidateBuf = Buffer.from(candidateHex, "ascii");
  if (expectedBuf.length !== candidateBuf.length) {
    return false;
  }
  return crypto.timingSafeEqual(expectedBuf, candidateBuf);
}

function computeHelloHmac(token, clientNonce, tsMs) {
  if (typeof clientNonce !== "string" || clientNonce.length < 16) {
    throw new TypeError("clientNonce must be a string with length >= 16");
  }
  assertNonNegativeInt(tsMs, "tsMs");
  return hmacSha256Hex(token, `hello:${clientNonce}:${tsMs}`);
}

function verifyHelloHmac(token, clientNonce, tsMs, candidateHex) {
  try {
    const expected = computeHelloHmac(token, clientNonce, tsMs);
    return constantTimeHexEqual(expected, candidateHex);
  } catch {
    return false;
  }
}

function computeHelloAckHmac(token, clientNonce, serverNonce, tsMs) {
  if (typeof clientNonce !== "string" || clientNonce.length < 16) {
    throw new TypeError("clientNonce must be a string with length >= 16");
  }
  if (typeof serverNonce !== "string" || serverNonce.length < 16) {
    throw new TypeError("serverNonce must be a string with length >= 16");
  }
  assertNonNegativeInt(tsMs, "tsMs");
  return hmacSha256Hex(token, `hello_ack:${clientNonce}:${serverNonce}:${tsMs}`);
}

function verifyHelloAckHmac(
  token,
  clientNonce,
  serverNonce,
  tsMs,
  candidateHex
) {
  try {
    const expected = computeHelloAckHmac(token, clientNonce, serverNonce, tsMs);
    return constantTimeHexEqual(expected, candidateHex);
  } catch {
    return false;
  }
}

function generateNonce(byteLength = 24) {
  return crypto.randomBytes(byteLength).toString("hex");
}

function buildEnvelope(type, payload, { seq = 0, tsMs = Date.now() } = {}) {
  return assertValidMessage({
    version: PROTOCOL_VERSION,
    type,
    seq,
    ts_ms: tsMs,
    payload,
  });
}

function buildHello({
  token,
  seq = 0,
  tsMs = Date.now(),
  clientNonce = generateNonce(),
  clientVersion = "0.1.0",
}) {
  const hmacSha256 = computeHelloHmac(token, clientNonce, tsMs);
  return buildEnvelope(
    "hello",
    {
      client_nonce: clientNonce,
      client_version: clientVersion,
      hmac_sha256: hmacSha256,
    },
    { seq, tsMs }
  );
}

function buildHeartbeat({ seq = 0, tsMs = Date.now(), clientTsMs = tsMs } = {}) {
  return buildEnvelope(
    "heartbeat",
    {
      client_ts_ms: clientTsMs,
    },
    { seq, tsMs }
  );
}

function buildGrantSingleMatch({
  seq = 0,
  tsMs = Date.now(),
  matchLabel = "jcc_standard",
} = {}) {
  return buildEnvelope(
    "grant_single_match",
    {
      match_label: matchLabel,
    },
    { seq, tsMs }
  );
}

function buildEmergencyStop({
  seq = 0,
  tsMs = Date.now(),
  reason = "stage_emergency_stop",
} = {}) {
  return buildEnvelope(
    "emergency_stop",
    {
      reason,
    },
    { seq, tsMs }
  );
}

function buildResumeFromPause({
  seq = 0,
  tsMs = Date.now(),
  note = "",
} = {}) {
  return buildEnvelope(
    "resume_from_pause",
    {
      note,
    },
    { seq, tsMs }
  );
}

module.exports = {
  PROTOCOL_SCHEMA_PATH,
  PROTOCOL_SCHEMA,
  PROTOCOL_VERSION,
  ProtocolValidationError,
  validateMessage,
  assertValidMessage,
  computeHelloHmac,
  verifyHelloHmac,
  computeHelloAckHmac,
  verifyHelloAckHmac,
  generateNonce,
  buildEnvelope,
  buildHello,
  buildHeartbeat,
  buildGrantSingleMatch,
  buildEmergencyStop,
  buildResumeFromPause,
};

/**
 * omnichat-zalo-sidecar/server.mjs
 * Lightweight, zero-framework Node.js daemon wrapping zca-js (v2.2.0)
 * Provides high-speed non-browser REST & SSE interfaces for Python OmniChat.
 */

import http from "node:http";
import fs from "node:fs/promises";
import { URL } from "node:url";
import { Zalo, ThreadType } from "zca-js";
import { imageSize } from "image-size";

const PORT = parseInt(process.env.ZALO_ZCA_PORT || process.env.ZALO_PORT || process.env.OMNICHAT_ZALO_PORT || "52195", 10);
const HOST = process.env.ZALO_HOST || process.env.OMNICHAT_ZALO_HOST || "127.0.0.1";

let api = null;
let currentZalo = null;
let currentCredentials = null;
let socketState = "idle"; // "idle" | "connecting" | "connected" | "disconnected" | "closed" | "error"
let ownId = null;
const startTime = Date.now();

// Circular event buffer for polling (stores last 500 events)
const MAX_BUFFER = 500;
const eventBuffer = [];
let eventCounter = 0;

// SSE subscribers
const sseClients = new Set();

function broadcastEvent(type, data) {
  eventCounter += 1;
  const eventObj = {
    id: eventCounter,
    type,
    timestamp: Date.now(),
    data,
  };

  eventBuffer.push(eventObj);
  if (eventBuffer.length > MAX_BUFFER) {
    eventBuffer.shift();
  }

  // Notify SSE clients
  const payload = `event: ${type}\ndata: ${JSON.stringify(eventObj)}\n\n`;
  for (const client of sseClients) {
    try {
      client.write(payload);
    } catch {
      sseClients.delete(client);
    }
  }
}

// Group Name to ID Cache & Friend ID/Name Cache (Fail-Closed Remediation)
const SELF_CLOUD_DEFAULT_ID = "7000000000000000202";
const DO_NOT_PROBE_IDS = new Set(["2000000000000000101"]);
const DO_NOT_PROBE_NAMES = [
  "protected vip alpha",
  "protected vip alpha",
  "protected vip beta",
  "protected family contact",
  "protected family contact",
  "protected alias contact",
  "84900000101",
];

const groupCache = new Map();
const friendCache = new Map();
const groupNameToIdMap = new Map();
const groupIdToNameMap = new Map();
const friendNameToIdMap = new Map();
const friendIdToNameMap = new Map();
let lastGroupFetch = 0;
let lastFriendFetch = 0;

function stripVietnameseAccents(str) {
  return String(str || "")
    .replace(/đ/g, "d")
    .replace(/Đ/g, "D")
    .normalize("NFD")
    .replace(/[\u0300-\u036f]/g, "")
    .toLowerCase()
    .trim();
}

function parseThreadTypeHint(raw) {
  if (raw === undefined || raw === null || raw === "") return undefined;
  if (raw === 0 || raw === "0") return ThreadType.User;
  if (raw === 1 || raw === "1") return ThreadType.Group;
  const norm = String(raw).trim().toLowerCase();
  if (norm === "user" || norm === "dm" || norm === "direct" || norm === "self") return ThreadType.User;
  if (norm === "group") return ThreadType.Group;
  const num = Number(raw);
  if (!Number.isNaN(num) && (num === ThreadType.User || num === ThreadType.Group)) return num;
  return undefined;
}

async function refreshGroupCache(force = false) {
  const now = Date.now();
  if (!force && groupCache.size > 0 && (now - lastGroupFetch) < 10 * 60 * 1000) {
    return groupCache;
  }
  if (!api || typeof api.getAllGroups !== "function") return groupCache;

  try {
    const groups = await api.getAllGroups();
    const gids = Object.keys(groups.gridVerMap || {});
    if (gids.length > 0 && typeof api.getGroupInfo === "function") {
      const info = await api.getGroupInfo(gids);
      const gridMap = info?.gridInfoMap || {};
      groupCache.clear();
      groupNameToIdMap.clear();
      groupIdToNameMap.clear();
      for (const [gid, gdata] of Object.entries(gridMap)) {
        if (gdata?.name) {
          const cleanName = gdata.name.trim();
          const entry = {
            id: String(gid),
            name: cleanName,
            totalMember: gdata.totalMember || 0,
            type: ThreadType.Group,
          };
          groupCache.set(String(gid), entry);
          groupNameToIdMap.set(cleanName.toLowerCase(), entry);
          groupIdToNameMap.set(String(gid), cleanName);
        }
      }
      lastGroupFetch = now;
      console.log(`[sidecar] Cached ${groupCache.size} group targets in memory.`);
    }
  } catch (err) {
    console.warn(`[sidecar] Group cache refresh error: ${err.message}`);
  }
  return groupCache;
}

async function refreshFriendCache(force = false) {
  const now = Date.now();
  if (!force && friendCache.size > 0 && (now - lastFriendFetch) < 10 * 60 * 1000) {
    return friendCache;
  }
  if (!api || typeof api.getAllFriends !== "function") return friendCache;

  try {
    const friends = await api.getAllFriends();
    if (Array.isArray(friends)) {
      friendCache.clear();
      friendNameToIdMap.clear();
      friendIdToNameMap.clear();
      for (const f of friends) {
        const uid = String(f?.userId || f?.userKey || "").trim();
        const displayName = f?.displayName || "";
        const zaloName = f?.zaloName || "";
        const dName = String(displayName || zaloName || f?.username || "").trim();
        if (uid) {
          const entry = {
            id: uid,
            displayName: f.displayName || "",
            zaloName: f.zaloName || "",
            name: dName || uid,
            type: ThreadType.User,
          };
          friendCache.set(uid, entry);
          friendIdToNameMap.set(uid, dName || uid);
          for (const cand of [displayName, zaloName, dName]) {
            const trimmed = String(cand || "").trim();
            if (trimmed) {
              friendNameToIdMap.set(trimmed.toLowerCase(), { id: uid, name: dName || trimmed, type: ThreadType.User });
              friendNameToIdMap.set(stripVietnameseAccents(trimmed), { id: uid, name: dName || trimmed, type: ThreadType.User });
            }
          }
        }
      }
      lastFriendFetch = now;
      console.log(`[sidecar] Cached ${friendCache.size} friend targets in memory.`);
    }
  } catch (err) {
    console.warn(`[sidecar] Friend cache refresh error: ${err.message}`);
  }
  return friendCache;
}

async function resolveTarget(rawTarget, options = {}) {
  const cleanTarget = String(rawTarget || "").trim();
  if (!cleanTarget) {
    return { error: "TARGET_NOT_FOUND", message: "Empty target", statusCode: 404 };
  }

  const lower = cleanTarget.toLowerCase();
  const asciiLower = stripVietnameseAccents(cleanTarget);
  const validOwnId = ownId && /^\d+$/.test(String(ownId)) ? String(ownId) : null;
  const expectedType = parseThreadTypeHint(options.expectedThreadType);

  // 1. Self-loopback ("cloud của tôi", "my cloud", "self", "7000000000000000202", or ownId)
  if (
    lower === "cloud của tôi" ||
    asciiLower === "cloud cua toi" ||
    lower === "my cloud" ||
    lower === "self" ||
    cleanTarget === SELF_CLOUD_DEFAULT_ID ||
    (validOwnId && cleanTarget === validOwnId)
  ) {
    if (expectedType !== undefined && expectedType !== ThreadType.User) {
      return {
        error: "RECIPIENT_LOCK_MISMATCH",
        message: `Self-loopback is ThreadType.User, expected ${options.expectedThreadType}`,
        statusCode: 409,
      };
    }
    return {
      targetId: String(validOwnId || SELF_CLOUD_DEFAULT_ID),
      threadType: ThreadType.User,
      resolvedName: "Cloud của tôi",
      isSelfLoopback: true,
    };
  }

  await refreshGroupCache();
  await refreshFriendCache();

  // 2. Exact numeric ID -> check groupCache / friendCache + options.expectedThreadType
  if (/^\d+$/.test(cleanTarget)) {
    const inFriend = friendCache.has(cleanTarget);
    const inGroup = groupCache.has(cleanTarget);

    if (inFriend && !inGroup) {
      const f = friendCache.get(cleanTarget);
      if (expectedType !== undefined && expectedType !== ThreadType.User) {
        return {
          error: "RECIPIENT_LOCK_MISMATCH",
          message: `Numeric ID ${cleanTarget} is User, expected ${options.expectedThreadType}`,
          statusCode: 409,
        };
      }
      return {
        targetId: cleanTarget,
        threadType: ThreadType.User,
        resolvedName: f.displayName || f.zaloName || f.name || cleanTarget,
        isSelfLoopback: false,
      };
    }

    if (inGroup && !inFriend) {
      const g = groupCache.get(cleanTarget);
      if (expectedType !== undefined && expectedType !== ThreadType.Group) {
        return {
          error: "RECIPIENT_LOCK_MISMATCH",
          message: `Numeric ID ${cleanTarget} is Group, expected ${options.expectedThreadType}`,
          statusCode: 409,
        };
      }
      return {
        targetId: cleanTarget,
        threadType: ThreadType.Group,
        resolvedName: g.name || cleanTarget,
        isSelfLoopback: false,
      };
    }

    if (inFriend && inGroup) {
      if (expectedType === ThreadType.Group) {
        const g = groupCache.get(cleanTarget);
        return { targetId: cleanTarget, threadType: ThreadType.Group, resolvedName: g.name || cleanTarget, isSelfLoopback: false };
      }
      if (expectedType === ThreadType.User) {
        const f = friendCache.get(cleanTarget);
        return { targetId: cleanTarget, threadType: ThreadType.User, resolvedName: f.displayName || f.zaloName || cleanTarget, isSelfLoopback: false };
      }
      return { error: "AMBIGUOUS_TARGET", statusCode: 409 };
    }

    return {
      targetId: cleanTarget,
      threadType: expectedType !== undefined ? expectedType : ThreadType.User,
      resolvedName: null,
      isSelfLoopback: false,
    };
  }

  // 3. Non-numeric: exact case-insensitive match on group.name, friend.displayName, friend.zaloName
  const collectCandidates = (predicate) => {
    const distinctById = new Map();
    for (const [gid, g] of groupCache.entries()) {
      const gName = String(g.name || "").trim();
      if (gName && predicate(gName)) {
        distinctById.set(String(gid), {
          targetId: String(gid),
          threadType: ThreadType.Group,
          resolvedName: gName,
          isSelfLoopback: false,
        });
      }
    }
    for (const [uid, f] of friendCache.entries()) {
      const dName = String(f.displayName || "").trim();
      const zName = String(f.zaloName || "").trim();
      if ((dName && predicate(dName)) || (zName && predicate(zName))) {
        distinctById.set(String(uid), {
          targetId: String(uid),
          threadType: ThreadType.User,
          resolvedName: dName || zName || uid,
          isSelfLoopback: false,
        });
      }
    }
    return Array.from(distinctById.values());
  };

  let exactMatches = collectCandidates((cand) => cand.toLowerCase() === lower);
  if (exactMatches.length === 0 && asciiLower) {
    exactMatches = collectCandidates((cand) => stripVietnameseAccents(cand) === asciiLower);
  }
  if (exactMatches.length > 1) {
    return { error: "AMBIGUOUS_TARGET", statusCode: 409 };
  }
  if (exactMatches.length === 1) {
    const matched = exactMatches[0];
    if (expectedType !== undefined && matched.threadType !== expectedType) {
      return { error: "RECIPIENT_LOCK_MISMATCH", statusCode: 409 };
    }
    return matched;
  }

  // 4. Substring match (len >= 4 ONLY; NEVER fail open to raw string)
  if (lower.length >= 4) {
    let subMatches = collectCandidates((cand) => cand.toLowerCase().includes(lower));
    if (subMatches.length === 0 && asciiLower.length >= 4) {
      subMatches = collectCandidates((cand) => stripVietnameseAccents(cand).includes(asciiLower));
    }
    if (subMatches.length > 1) {
      return { error: "AMBIGUOUS_TARGET", statusCode: 409 };
    }
    if (subMatches.length === 1) {
      const matched = subMatches[0];
      if (expectedType !== undefined && matched.threadType !== expectedType) {
        return { error: "RECIPIENT_LOCK_MISMATCH", statusCode: 409 };
      }
      return matched;
    }
  }

  return { error: "TARGET_NOT_FOUND", statusCode: 404 };
}

function parseJsonBody(req) {
  return new Promise((resolve, reject) => {
    let body = "";
    req.on("data", (chunk) => {
      body += chunk;
      if (body.length > 20 * 1024 * 1024) {
        // 20MB limit
        reject(new Error("Payload too large"));
      }
    });
    req.on("end", () => {
      if (!body) return resolve({});
      try {
        resolve(JSON.parse(body));
      } catch (err) {
        reject(new Error("Invalid JSON: " + err.message));
      }
    });
    req.on("error", reject);
  });
}

function sendJson(res, statusCode, data) {
  const body = JSON.stringify(data);
  res.writeHead(statusCode, {
    "Content-Type": "application/json; charset=utf-8",
    "Content-Length": Buffer.byteLength(body),
    "Access-Control-Allow-Origin": "*",
  });
  res.end(body);
}

function sendError(res, statusCode, message, details = null) {
  sendJson(res, statusCode, {
    success: false,
    error: message,
    details,
  });
}

function sanitizeCookies(rawCookies) {
  if (!rawCookies) return [];
  let cookieArr = Array.isArray(rawCookies) ? rawCookies : rawCookies.cookies;
  if (!cookieArr && typeof rawCookies === "string") {
    cookieArr = rawCookies.split(";").map((part) => {
      const [k, ...v] = part.trim().split("=");
      return { key: k, name: k, value: v.join("="), domain: "zalo.me", path: "/" };
    });
  }
  if (!Array.isArray(cookieArr)) return [];

  return cookieArr.map((c) => {
    const copy = { ...c, key: c.key || c.name };
    // Fix tough-cookie timestamp unit bug:
    // Playwright returns expires as seconds (< 1e11), but tough-cookie treats numbers as ms,
    // causing dates to evaluate to Jan 1970 (expired 50+ years ago).
    if (typeof copy.expires === "number" && copy.expires > 0) {
      if (copy.expires < 1e11) {
        copy.expires = Math.round(copy.expires * 1000);
      }
    } else if (copy.expires === -1 || copy.expires === undefined || copy.expires === null) {
      delete copy.expires;
    }
    if (typeof copy.domain === "string" && copy.domain.startsWith(".")) {
      copy.domain = copy.domain.slice(1);
    }
    return copy;
  });
}

async function handleLogin(credentials, selfListen = false) {
  if (!credentials || !credentials.cookie || !credentials.imei || !credentials.userAgent) {
    throw new Error("Missing required credentials: cookie, imei, userAgent");
  }

  // Teardown existing listener if any
  if (api?.listener) {
    try {
      api.listener.stop?.();
    } catch {
      /* ignore */
    }
  }

  currentCredentials = credentials;
  currentZalo = new Zalo({
    selfListen: Boolean(selfListen),
    imageMetadataGetter: async (filePath) => {
      try {
        const stat = await fs.stat(filePath);
        const buf = await fs.readFile(filePath);
        const dims = imageSize(buf);
        return {
          size: stat.size,
          width: dims.width || 800,
          height: dims.height || 600,
        };
      } catch (err) {
        console.warn(`[sidecar] imageMetadataGetter fallback for ${filePath}: ${err.message}`);
        const stat = await fs.stat(filePath);
        return {
          size: stat.size,
          width: 800,
          height: 600,
        };
      }
    },
  });

  socketState = "connecting";
  console.log("[sidecar] Authenticating with Zalo via zca-js...");

  const sanitizedCookie = sanitizeCookies(credentials.cookie);

  api = await currentZalo.login({
    cookie: sanitizedCookie,
    imei: credentials.imei,
    userAgent: credentials.userAgent,
  });

  try {
    ownId = api.getOwnId?.() || "authenticated-user";
  } catch {
    ownId = "authenticated-user";
  }

  console.log(`[sidecar] Authentication succeeded. Own ID: ${ownId}`);

  // Setup WebSocket real-time listener
  if (api.listener) {
    api.listener.on("connected", () => {
      socketState = "connected";
      console.log("[sidecar] WebSocket connected to Zalo wire gateway.");
      broadcastEvent("system", { status: "connected" });
    });

    api.listener.on("disconnected", (code, reason) => {
      socketState = "disconnected";
      console.warn(`[sidecar] WebSocket disconnected: code=${code}, reason=${reason}`);
      broadcastEvent("system", { status: "disconnected", code, reason });
    });

    api.listener.on("closed", (code, reason) => {
      socketState = "closed";
      console.warn(`[sidecar] WebSocket closed: code=${code}, reason=${reason}`);
      broadcastEvent("system", { status: "closed", code, reason });
    });

    api.listener.on("error", (err) => {
      socketState = "error";
      console.warn(`[sidecar] WebSocket error: ${String(err)}`);
      broadcastEvent("system", { status: "error", error: String(err) });
    });

    api.listener.on("message", (msg) => {
      broadcastEvent("message", msg);
    });

    api.listener.on("reaction", (rc) => {
      broadcastEvent("reaction", rc);
    });

    api.listener.on("group_event", (ev) => {
      broadcastEvent("group_event", ev);
    });

    api.listener.start({ retryOnClose: true });
    console.log("[sidecar] WebSocket event listener started.");
  }

  return { success: true, ownId, socketState };
}

const server = http.createServer(async (req, res) => {
  res.status = (statusCode) => ({
    json: (payload) => {
      sendJson(res, statusCode, payload && typeof payload === "object" && !("success" in payload) ? { success: false, ...payload } : payload);
      return res;
    },
  });
  const reqUrl = new URL(req.url, `http://${req.headers.host || "127.0.0.1"}`);
  const pathname = reqUrl.pathname;
  const method = req.method.toUpperCase();

  // CORS Preflight
  if (method === "OPTIONS") {
    res.writeHead(204, {
      "Access-Control-Allow-Origin": "*",
      "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
      "Access-Control-Allow-Headers": "Content-Type",
    });
    res.end();
    return;
  }

  try {
    // 1. Health & Status
    if (method === "GET" && (pathname === "/health" || pathname === "/status")) {
      sendJson(res, 200, {
        status: "ok",
        authenticated: Boolean(api),
        socketState,
        ownId,
        bufferedEvents: eventBuffer.length,
        totalEventsRecorded: eventCounter,
        uptimeSeconds: Math.round((Date.now() - startTime) / 1000),
      });
      return;
    }

    // 2. Login Endpoint
    if (method === "POST" && pathname === "/login") {
      const body = await parseJsonBody(req);
      const result = await handleLogin(body.credentials || body, body.selfListen);
      sendJson(res, 200, result);
      return;
    }

    // All operational endpoints below require active authentication
    if (!api) {
      sendError(res, 401, "Not authenticated. Call /login with session credentials first.");
      return;
    }

    // 3. Send Message / Media
    if (method === "POST" && pathname === "/send") {
      let clientDisconnected = false;
      res.on("close", () => {
        if (!res.writableEnded) clientDisconnected = true;
      });

      const body = await parseJsonBody(req);
      const target = String(body.target || "").trim();
      const message = body.message != null ? String(body.message) : "";
      const caption = body.caption != null ? String(body.caption) : "";
      const files = Array.isArray(body.files) ? body.files : (body.files ? [body.files] : []);
      const quote = body.quote || undefined;
      const explicitType = body.type !== undefined && body.type !== null ? Number(body.type) : undefined;
      const isTest = Boolean(body.isTest || body.is_test);
      const expectedTargetId = body.expectedTargetId ?? body.expected_target_id;
      const expectedThreadType = body.expectedThreadType ?? body.expected_thread_type;
      const tag = body.tag != null ? String(body.tag) : undefined;

      if (!target) {
        sendError(res, 400, "Missing required parameter: target (threadId or userId)");
        return;
      }

      // Resolve target contact/group to canonical ID (fail-closed)
      const resolved = await resolveTarget(target, { expectedThreadType });
      if (resolved.error) return res.status(resolved.statusCode || 404).json(resolved);

      const { targetId, threadType: autoType, resolvedName, isSelfLoopback } = resolved;
      const threadType = explicitType !== undefined ? explicitType : autoType;

      const isDoNotProbe =
        DO_NOT_PROBE_IDS.has(String(targetId)) ||
        DO_NOT_PROBE_NAMES.includes(target.toLowerCase()) ||
        DO_NOT_PROBE_NAMES.includes(stripVietnameseAccents(target)) ||
        (resolvedName && (
          DO_NOT_PROBE_NAMES.includes(String(resolvedName).toLowerCase()) ||
          DO_NOT_PROBE_NAMES.includes(stripVietnameseAccents(resolvedName))
        ));

      if (isTest && (!isSelfLoopback || isDoNotProbe)) {
        return res.status(403).json({
          error: "TEST_TARGET_FORBIDDEN",
          message: "Test/probe messages are restricted exclusively to self-loopback (Cloud của tôi).",
          target,
          targetId,
          statusCode: 403,
        });
      }

      if (expectedTargetId !== undefined && expectedTargetId !== null && String(expectedTargetId).trim() !== "") {
        if (String(targetId) !== String(expectedTargetId).trim()) {
          return res.status(409).json({
            error: "RECIPIENT_LOCK_MISMATCH",
            message: `Resolved targetId=${targetId} mismatches expectedTargetId=${expectedTargetId}`,
            targetId,
            expectedTargetId: String(expectedTargetId).trim(),
            statusCode: 409,
          });
        }
      }

      if (expectedThreadType !== undefined && expectedThreadType !== null && String(expectedThreadType).trim() !== "") {
        const parsedExpectedType = parseThreadTypeHint(expectedThreadType);
        if (parsedExpectedType === undefined || threadType !== parsedExpectedType) {
          return res.status(409).json({
            error: "RECIPIENT_LOCK_MISMATCH",
            message: `Resolved threadType=${threadType} mismatches expectedThreadType=${expectedThreadType}`,
            threadType,
            expectedThreadType,
            statusCode: 409,
          });
        }
      }

      if (clientDisconnected) {
        console.warn(`[sidecar] Client disconnected before api.sendMessage for target=${targetId}; aborting send.`);
        return;
      }

      const textContent = caption || message || "";
      const msgPayload = {
        msg: caption || message || "",
      };
      if (quote) {
        msgPayload.quote = quote;
      }
      if (files.length > 0) {
        msgPayload.attachments = files;
      }

      console.log(`[sidecar] Sending message to ${target} -> ${targetId} (${resolvedName || "direct"}, type=${threadType}, files=${files.length}${tag ? `, tag=${tag}` : ""})...`);
      let result;
      if (typeof api.sendMessage === "function") {
        try {
          result = await api.sendMessage(msgPayload, targetId, threadType);
        } catch (firstErr) {
          // Fallback to string message if object schema rejected
          if (files.length === 0 && !quote) {
            result = await api.sendMessage(textContent, targetId, threadType);
          } else {
            throw firstErr;
          }
        }
      } else {
        throw new Error("api.sendMessage method not available in zca-js instance");
      }

      if (!clientDisconnected && !res.writableEnded) {
        sendJson(res, 200, {
          success: true,
          target,
          targetId,
          resolvedName,
          threadType,
          isSelfLoopback: Boolean(isSelfLoopback),
          tag,
          result,
        });
      }
      return;
    }

    // 4. Recall / Undo Message
    if (method === "POST" && pathname === "/recall") {
      const body = await parseJsonBody(req);
      const { threadId, target, msgId, cliMsgId, type } = body;
      const rawTarget = threadId || target;

      if (!rawTarget || !msgId) {
        sendError(res, 400, "Missing required parameters: threadId/target, msgId");
        return;
      }

      const resolved = await resolveTarget(rawTarget, { expectedThreadType: type });
      if (resolved.error) return res.status(resolved.statusCode || 404).json(resolved);
      const { targetId, threadType: resolvedType } = resolved;
      const finalType = type !== undefined ? Number(type) : resolvedType;

      if (typeof api.undo !== "function") {
        sendError(res, 501, "api.undo not supported by this zca-js version");
        return;
      }

      console.log(`[sidecar] Recalling message msgId=${msgId} in thread=${targetId}...`);
      const undoPayload = {
        msgId: String(msgId),
        cliMsgId: String(cliMsgId || msgId),
      };
      const result = await api.undo(undoPayload, targetId, finalType);
      sendJson(res, 200, { success: true, targetId, result });
      return;
    }

    // 4.5. Get All Friends
    if (method === "GET" && pathname === "/friends") {
      if (typeof api.getAllFriends === "function") {
        try {
          const friends = await api.getAllFriends();
          sendJson(res, 200, { success: true, count: friends.length, friends });
          return;
        } catch (fErr) {
          sendError(res, 500, `getAllFriends error: ${fErr.message}`);
          return;
        }
      }
      sendError(res, 501, "api.getAllFriends not supported");
      return;
    }

    // 5. Get Groups
    if (method === "GET" && pathname === "/groups") {
      await refreshGroupCache(true);
      const groupsList = Array.from(groupCache.values());
      sendJson(res, 200, { success: true, count: groupsList.length, groups: groupsList });
      return;
    }

    // 6. Get Group Info
    if (method === "GET" && pathname === "/group-info") {
      const groupId = reqUrl.searchParams.get("groupId");
      if (!groupId) {
        sendError(res, 400, "Missing required query parameter: groupId");
        return;
      }
      if (typeof api.getGroupInfo !== "function") {
        sendError(res, 501, "api.getGroupInfo not supported");
        return;
      }
      const info = await api.getGroupInfo(groupId);
      sendJson(res, 200, { success: true, info });
      return;
    }

    // 7. Get Chat History (supports both User type=0 and Group type=1; 53.ACT.295 DoD-2)
    if (method === "GET" && pathname === "/history") {
      const rawTarget = reqUrl.searchParams.get("threadId") || reqUrl.searchParams.get("target");
      const explicitTypeParam = reqUrl.searchParams.get("type");
      const syncCursor = reqUrl.searchParams.get("syncCursor") || reqUrl.searchParams.get("lastSyncedMsgId") || "";
      const count = parseInt(reqUrl.searchParams.get("count") || "30", 10);
      if (!rawTarget) {
        sendError(res, 400, "Missing query parameter: threadId or target");
        return;
      }
      const resolved = await resolveTarget(rawTarget, {
        expectedThreadType: explicitTypeParam !== null && explicitTypeParam !== undefined && explicitTypeParam !== "" ? explicitTypeParam : undefined,
      });
      if (resolved.error) return res.status(resolved.statusCode || 404).json(resolved);
      const { targetId, threadType: autoType, resolvedName } = resolved;
      const threadType = explicitTypeParam !== null && explicitTypeParam !== undefined && explicitTypeParam !== ""
        ? Number(explicitTypeParam)
        : autoType;

      try {
        if (threadType === ThreadType.Group && typeof api.getGroupChatHistory === "function") {
          const history = await api.getGroupChatHistory(targetId, count);
          if (Array.isArray(history) && history.length > 0) {
            sendJson(res, 200, {
              success: true,
              target: rawTarget,
              targetId,
              resolvedName,
              threadType,
              sync_stage: "IDLE",
              requires_dom_sync: false,
              history,
            });
            return;
          }
        }
      } catch (histErr) {
        // Fall through to eventBuffer check
      }
      const matching = eventBuffer
        .filter(e => e.type === "message" && (
          e.data?.threadId === targetId ||
          e.data?.target === targetId ||
          e.data?.uidFrom === targetId ||
          e.data?.idTo === targetId ||
          e.data?.dName === rawTarget ||
          (resolvedName && e.data?.dName === resolvedName)
        ))
        .slice(-count);

      const cursorReached = syncCursor
        ? matching.some(e => String(e.id || e.data?.msgId || "") === String(syncCursor))
        : (matching.length > 0 && threadType !== ThreadType.User);

      if (threadType === ThreadType.User || matching.length === 0 || (syncCursor && !cursorReached)) {
        sendJson(res, 200, {
          success: false,
          target: rawTarget,
          targetId,
          resolvedName,
          threadType,
          sync_stage: "REQUIRES_DOM_SYNC",
          requires_dom_sync: true,
          reason: threadType === ThreadType.User
            ? "Zalo 1-on-1 User DM history requires headless Playwright DOM extraction when wire API lacks getUserChatHistory"
            : "In-memory eventBuffer does not cover requested sync_cursor",
          history: matching,
          fallback: "eventBuffer",
        });
        return;
      }

      sendJson(res, 200, {
        success: true,
        target: rawTarget,
        targetId,
        resolvedName,
        threadType,
        sync_stage: "IDLE",
        requires_dom_sync: false,
        history: matching,
        fallback: "eventBuffer",
      });
      return;
    }

    // 8. Real-Time Inbound SSE Streaming (/events)
    if (method === "GET" && pathname === "/events") {
      res.writeHead(200, {
        "Content-Type": "text/event-stream",
        "Cache-Control": "no-cache",
        "Connection": "keep-alive",
        "Access-Control-Allow-Origin": "*",
      });
      res.write(": heartbeat\n\n");
      sseClients.add(res);

      res.on("close", () => {
        sseClients.delete(res);
      });
      return;
    }

    // 9. Poll Buffered Events (/events/poll?sinceId=...)
    if (method === "GET" && pathname === "/events/poll") {
      const sinceId = parseInt(reqUrl.searchParams.get("sinceId") || "0", 10);
      const limit = parseInt(reqUrl.searchParams.get("limit") || "100", 10);
      const events = eventBuffer.filter((e) => e.id > sinceId).slice(0, limit);
      sendJson(res, 200, {
        success: true,
        events,
        latestId: eventCounter,
      });
      return;
    }

    // 10. Graceful Shutdown
    if (method === "POST" && pathname === "/shutdown") {
      console.log("[sidecar] Shutdown requested.");
      if (api?.listener) {
        try {
          api.listener.stop?.();
        } catch {
          /* ignore */
        }
      }
      sendJson(res, 200, { success: true, message: "Sidecar shutting down" });
      setTimeout(() => process.exit(0), 200);
      return;
    }

    // 404 Route Not Found
    sendError(res, 404, `Endpoint ${method} ${pathname} not found`);
  } catch (err) {
    console.error(`[sidecar] Error processing request ${method} ${pathname}:`, err);
    sendError(res, 500, err.message, err.stack);
  }
});

server.listen(PORT, HOST, () => {
  console.log(`[sidecar] OmniChat Zalo Protocol Sidecar running at http://${HOST}:${PORT}`);
  console.log(`[sidecar] Status: http://${HOST}:${PORT}/status`);
});

// Handle graceful termination
process.on("SIGTERM", () => {
  console.log("[sidecar] Received SIGTERM, stopping...");
  if (api?.listener) api.listener.stop?.();
  process.exit(0);
});

process.on("SIGINT", () => {
  console.log("[sidecar] Received SIGINT, stopping...");
  if (api?.listener) api.listener.stop?.();
  process.exit(0);
});

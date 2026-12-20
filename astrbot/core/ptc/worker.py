"""Standalone V8 worker. No AstrBot imports or Python bindings in the isolate."""

import json
import sys

_HEAP_LIMIT = 128 * 1024 * 1024

# Keep the transport in a closure. The AsyncFunction sees only its arguments
# and V8 globals. Even malformed source cannot escape into the enclosing code.
_BOOTSTRAP = r"""
(payload, committed) => {
    "use strict";
    // mini-racer's timer normally constructs a shared buffer per call. Bind
    // one private clock before removing the binary constructors instead.
    const wait = Atomics.waitAsync.bind(null, new Int32Array(new SharedArrayBuffer(4)), 0, 0);
    const timers = new Set();
    let timerId = 0;
    globalThis.setTimeout = (callback, delay = 0, ...args) => {
        const id = ++timerId;
        timers.add(id);
        Promise.resolve(wait(Number(delay) || 0).value).then(() => {
            if (timers.delete(id)) callback(...args);
        });
        return id;
    };
    globalThis.clearTimeout = id => { timers.delete(id); };

    // V8's heap quota does not cover binary backing stores.
    for (const key of Object.getOwnPropertyNames(globalThis)) {
        if (key === "WebAssembly" || key === "ArrayBuffer" ||
            key === "SharedArrayBuffer" || key === "DataView" ||
            (key.endsWith("Array") && key !== "Array"))
            delete globalThis[key];
    }
    const {code, names} = JSON.parse(payload);
    const {parse, stringify} = JSON;
    const state = parse(committed);
    // Rebinding must fail instead of silently losing the replacement object.
    Object.defineProperty(globalThis, "state", {value: state});
    const {getPrototypeOf, getOwnPropertyDescriptor, create, setPrototypeOf} = Object;
    const {hasOwn} = Object, asString = String;
    const {ownKeys} = Reflect;
    const {isArray} = Array, {isFinite} = Number;
    const objectProto = Object.prototype, arrayProto = Array.prototype;
    const ancestors = new Set();
    const has = ancestors.has.bind(ancestors), add = ancestors.add.bind(ancestors);
    const remove = ancestors.delete.bind(ancestors);
    // Copy data properties only. JSON.stringify alone drops functions, invokes
    // toJSON and turns holes and non-finite numbers into null.
    function snapshot(value) {
        if (value === null || typeof value === "string" ||
            typeof value === "boolean" || isFinite(value)) return value;
        if (typeof value !== "object" || has(value) || value === tools)
            throw Error("state requires acyclic JSON data");
        const array = isArray(value), proto = getPrototypeOf(value);
        if (array ? proto !== arrayProto : proto !== objectProto && proto !== null)
            throw Error("state requires plain JSON objects and arrays");
        add(value);
        const result = array ? setPrototypeOf([], null) : create(null);
        const keys = ownKeys(value);
        let count = 0;
        for (let i = 0; i < keys.length; ++i) {
            const key = keys[i];
            if (array && key === "length") continue;
            const field = getOwnPropertyDescriptor(value, key);
            if (typeof key !== "string" || !field.enumerable || !hasOwn(field, "value") ||
                (array && key !== asString(count++)))
                throw Error("state contains a non-JSON property");
            result[key] = snapshot(field.value);
        }
        if (array && count !== value.length) throw Error("state contains a sparse array");
        remove(value);
        return result;
    }
    const AsyncFunction = (async () => {}).constructor;
    const output = [], events = [], pending = new Map();
    const register = pending.set.bind(pending), lookup = pending.get.bind(pending);
    const forget = pending.delete.bind(pending);
    const size = getOwnPropertyDescriptor(Map.prototype, "size").get.bind(pending);
    const PromiseCtor = Promise;
    const enqueue = events.push.bind(events), join = events.join.bind(events);
    let terminal, sequence = 0;
    function send(event) {
        terminal ??= stringify(setPrototypeOf(event, null));
    }
    function text(value) {
        return typeof value === "string" ? value : stringify(value) ?? String(value);
    }
    const tools = Object.create(null);
    for (const name of names) {
        tools[name] = args => new PromiseCtor((resolve, reject) => {
            if (terminal) return;
            const id = ++sequence;
            if (id > 128) {
                // Seal the batch before argument serialization can reenter tools.
                send({type: "error", message: "Exceeded 128 tool calls"});
            }
            const index = enqueue("") - 1;
            try {
                events[index] = stringify({__proto__: null, id, name, args});
            } catch {
                // Even unserializable arguments consume a request.
                events[index] = stringify({__proto__: null, id, name});
            }
            if (!terminal) register(id, {resolve, reject});
        });
    }
    const console = {log: (...args) => output.push(args.map(text).join(" "))};
    let serialized;
    const images = setPrototypeOf([], null);
    const emit = ref => {
        if (typeof ref !== "string") throw Error("Expected an image reference");
        images[images.length] = ref;
    };
    const run = new AsyncFunction("tools", "console", "emit_image", '"use strict";\n' + code);
    run(tools, console, emit).then(value => {
        if (value !== undefined) output.push(text(value));
        serialized = stringify(snapshot(state));
        if (size()) throw Error("Program returned with unfinished tool calls");
        send({type: "done", output: output.join("\n"), images});
    }).catch(error => send({type: "error", message: String(error)}));

    return response => {
        if (response === undefined) return serialized;
        if (response) {
            const {id, value, error, message} = parse(response);
            const call = lookup(id);
            forget(id);
            if (error) call.reject(Object.assign(Error(error + ": " + message), {code: error}));
            else call.resolve(value);
            return;
        }
        // Include requests issued in the same turn as an early return or abort.
        const batch = '{"result":' + (terminal ?? '{"type":"calls"}') +
            ',"calls":[' + join(",") + ']}';
        events.length = 0;
        return batch;
    };
}
"""


def main() -> None:
    """Run each request in a fresh isolate and exchange only JSON strings."""
    sys.path.insert(0, sys.argv[1])
    try:
        from py_mini_racer import JSOOMException, mini_racer
    except Exception as exc:
        # Consume the first request so a broken pipe cannot mask the diagnosis.
        sys.stdin.buffer.readline()
        print(
            json.dumps({"type": "fatal", "message": f"Cannot load mini-racer: {exc}"}),
            flush=True,
        )
        return

    for request in sys.stdin.buffer:
        engine = None
        try:
            with mini_racer() as engine:
                engine.set_hard_memory_limit(_HEAP_LIMIT)
                try:
                    program = json.loads(request)
                    committed = program.pop("state")
                    advance = engine.eval(_BOOTSTRAP)(json.dumps(program), committed)
                    response = ""
                    while True:
                        # Separate isolate entries let V8 drain Promise callbacks
                        # (including newly issued calls) before taking the batch.
                        if response and response != "null\n":
                            advance(response)
                        batch = json.loads(advance(""))
                        event = batch["result"]
                        event["calls"] = batch["calls"]
                        if event["type"] == "done":
                            # Avoid stringifying the entire snapshot twice in V8.
                            event["state"] = advance()
                        # A single large allocation can return before the next GC,
                        # when mini-racer normally enforces its hard limit.
                        if (
                            engine.was_hard_memory_limit_reached()
                            or engine.heap_stats()["used_heap_size"] > _HEAP_LIMIT
                        ):
                            raise JSOOMException("V8 memory limit reached")
                        if event["type"] != "calls":
                            break
                        print(json.dumps(event), flush=True)
                        response = sys.stdin.buffer.readline().decode()
                        if not response:
                            return
                finally:
                    # Promise callbacks can terminate without raising JSOOMException.
                    if engine.was_hard_memory_limit_reached():
                        raise JSOOMException("V8 memory limit reached")
        except JSOOMException:
            print(
                json.dumps(
                    {"type": "fatal", "message": "V8 exceeded 128 MiB memory limit"}
                ),
                flush=True,
            )
            return
        except Exception as exc:
            if engine is None:
                print(
                    json.dumps(
                        {"type": "fatal", "message": f"Cannot start mini-racer: {exc}"}
                    ),
                    flush=True,
                )
                return
            event = {"type": "error", "message": str(exc)}
        print(json.dumps(event), flush=True)


if __name__ == "__main__":
    main()

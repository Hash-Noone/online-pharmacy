const fs = require("node:fs");
const vm = require("node:vm");

const [page, role] = process.argv.slice(2);
const data = JSON.parse(fs.readFileSync(0, "utf8"));
const elements = new Map();
const html = [];

function element() {
    return {
        value: "newest",
        addEventListener() {},
        classList: { add() {}, remove() {} },
        appendChild(child) { html.push(child.innerHTML); },
    };
}

const context = vm.createContext({
    document: {
        addEventListener() {},
        createElement: element,
        getElementById(id) {
            if (!elements.has(id)) elements.set(id, element());
            return elements.get(id);
        },
        querySelectorAll() { return []; },
    },
    localStorage: { getItem(key) { return key === "role" ? role : "test-token"; } },
    fetch: async url => {
        const path = url.split("?")[0];
        if (!(path in data)) throw new Error("Unexpected request: " + url);
        return { ok: true, status: 200, json: async () => data[path] };
    },
    console: { error(...args) { console.error(...args); process.exitCode = 1; } },
});

for (const script of ["nav", page]) {
    vm.runInContext(fs.readFileSync("frontend/js/" + script + ".js", "utf8"), context);
}
setImmediate(() => console.log(JSON.stringify(html)));

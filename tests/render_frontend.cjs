const fs = require("node:fs");
const vm = require("node:vm");

const [page, role, updateStatus] = process.argv.slice(2);
const data = JSON.parse(fs.readFileSync(0, "utf8"));
const elements = new Map();
const html = [];
const requests = [];
const alerts = [];
const statusSelect = {
    dataset: { id: data["/admin/orders"][0].id },
    addEventListener(event, listener) { this[event] = listener; },
};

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
        querySelectorAll(selector) {
            return updateStatus && selector === ".order-status-select" ? [statusSelect] : [];
        },
    },
    localStorage: { getItem(key) { return key === "role" ? role : "test-token"; } },
    fetch: async (url, options = {}) => {
        const path = url.split("?")[0];
        if (!(path in data)) throw new Error("Unexpected request: " + url);
        const result = data[path];
        requests.push({ path, method: options.method || "GET", body: options.body });
        if (options.method === "PUT" && !result.detail) {
            data["/admin/orders"][0].status = result.status;
            data["/medicines"][0].stock += 1;
        }
        return { ok: !result.detail, status: result.detail ? 400 : 200, json: async () => result };
    },
    alert(message) { alerts.push(message); },
    console: { error(...args) { console.error(...args); process.exitCode = 1; } },
});

for (const script of ["nav", page]) {
    vm.runInContext(fs.readFileSync("frontend/js/" + script + ".js", "utf8"), context);
}
setImmediate(() => {
    if (!updateStatus) {
        console.log(JSON.stringify(html));
        return;
    }
    statusSelect.value = updateStatus;
    statusSelect.change();
    setImmediate(() => console.log(JSON.stringify({ html, requests, alerts, statusSelect })));
});

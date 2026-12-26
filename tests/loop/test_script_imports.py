import subprocess
import sys

import pytest

from helmraiser.loop.script_imports import _resolve_path, scan_imports, source_kind


def test_import_forms():
    assert (
        scan_imports(r"""
        import "./side-effect";
        import thing from "./default";
        import { header } from "./named";
        import * as ns from "./namespace";
        import type { T } from "./types";
        export type { T } from "./types";
        export { thing as alias } from "./re-export";
        export * from "./all";
        export * as other from "./all-as";
        import('./dynamic', { with: { type: "json" } });
        type U = import("./type-query").U;
        const mod = require('./commonjs');
        import cjs = require("./equals");
        const spread = [...require('./spread')];
        import /* comment */ ("./commented");
        import("./prefix" + suffix);
        require('./directory/' + file);
        require(variable);
        obj.require("./not-require");
        obj?.require("./not-optional-require");
        obj.import("./not-import");
        import "./é\x2ets";
        import "./\u0078\u{79}\uD83C\uDF0D";
        import './it\'s';
        import './bad\u{}';
        """)
        == (
            "./side-effect",
            "./default",
            "./named",
            "./namespace",
            "./types",
            "./types",
            "./re-export",
            "./all",
            "./all-as",
            "./dynamic",
            "./type-query",
            "./commonjs",
            "./equals",
            "./spread",
            "./commented",
            "./é.ts",
            "./xy🌍",
            "./it's",
            "./badu{}",
        )
    )


def test_skips_non_code():
    assert scan_imports(r"""
        // import './line';
        /* const not = require('./block'); */
        "import('./double')";
        'require("./single")';
        const text = `import('./text') \` \${ require('./escaped-hole') }
            ${ `${import('./inner-hole')} ${ { r: require('./object-in-hole') } }` }
            ${ import('./outer-hole') } require('./more-text')`;
        const re = /[//]require("fake-regex")[/'"]/gi;
        import './after-regex';
        function f() { return /import('fake-return')\/\//; }
        const quotient = count / require('./divisor');
        """) == ("./inner-hole", "./object-in-hole", "./outer-hole", "./after-regex", "./divisor")


def test_recovers_at_literal_boundaries():
    assert scan_imports("""
        const jsx = <p>Don't</p>;
        import './after-apostrophe';
        const other = <p>text</p>; import './after-closing-tag'; const ratio = 2 / x;
        const broken = /never closed
        import './after-broken-regex';
        """) == ("./after-apostrophe", "./after-closing-tag", "./after-broken-regex")
    # A failed probe must not hide a later balanced literal on the same line.
    assert scan_imports(r""" '\' import "./second"; """) == ("./second",)
    assert scan_imports(r'= /[ ; /require("bad")/; import "./real";') == ("./real",)


def test_hostile_input_finishes():
    subprocess.run(
        [
            sys.executable,
            "-c",
            r"""
from helmraiser.loop.script_imports import scan_imports
for text in ("'" * 200_000, r"\'" * 100_000, "`" * 200_000,
             "/" * 200_000, ("`" + "${") * 100_000, r"= /[ \/" * 50_000):
    assert scan_imports(text) == ()
""",
        ],
        check=True,
        timeout=15,
    )


def test_source_kind():
    for suffix in (".ts", ".tsx", ".js", ".jsx", ".mts", ".cts", ".mjs", ".cjs"):
        assert source_kind(f"src/view{suffix}") == "script"
        for path in (
            f"src/view.test{suffix}",
            f"view.spec{suffix}",
            f"src/__mocks__/view{suffix}",
            f"__tests__/nested/view{suffix}",
        ):
            assert source_kind(path) is None
            assert source_kind(path, include_excluded_scripts=True) == "script"
    for path in ("ambient.d.ts", "ambient.d.mts", "ambient.d.cts"):
        assert source_kind(path) is None
        assert source_kind(path, include_excluded_scripts=True) == "script"
    assert source_kind("__tests__/test_model.spec.py") == "python"
    assert source_kind("src/model.test.helper.ts") == "script"
    assert source_kind("src/__tests__.js") == "script"
    assert source_kind("src/view.TS") is None
    assert source_kind("src/view.css") is None


@pytest.mark.parametrize(
    ("target", "expected"),
    [
        ("./x.js", "src/x.ts"),
        ("./y.js", "src/y.tsx"),
        ("./y.jsx", "src/y.tsx"),
        ("./x.mjs", "src/x.mts"),
        ("./x.cjs", "src/x.cts"),
        ("./z.js", "src/z.js"),
        ("./x.ts", "src/x.ts"),
        ("./x", "src/x.ts"),
        ("./pkg", "src/pkg/index.tsx"),
        ("..", "index.js"),
        ("../../decoy", None),
        ("/decoy", None),
        ("../node_modules/x", None),
    ],
)
def test_resolve_script_path(target, expected):
    sources = {
        "src/x.ts",
        "src/x.tsx",
        "src/x.js",
        "src/y.tsx",
        "src/x.mts",
        "src/x.cts",
        "src/z.js",
        "src/pkg/index.tsx",
        "src/pkg/index.js",
        "index.js",
        "decoy.ts",
        "node_modules/x.ts",
    }
    assert _resolve_path("src", target, sources) == expected

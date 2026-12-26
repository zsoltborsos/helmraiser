import subprocess
import sys

import pytest

from helmraiser.loop.script_imports import ScriptResolver, _resolve_path, scan_imports, source_kind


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


def test_jsx_text_does_not_consume_same_line_imports():
    assert scan_imports("""
        const view = <p>Don't {require('./labels').forget}</p>; import './after';
        const fragment = <>Don't <View title="Don't" icon={require('./icon')} />
            <p>'Remember' require('./not-code') {import('./more')}</p></>;
        const nested = <p>{ok && <View>Don't {require('./child')}</View>}</p>;
        const assertion = <View>require('./not-jsx');
        """) == ("./labels", "./after", "./icon", "./more", "./child", "./not-jsx")


def test_jsx_tag_comments_do_not_open_expression_holes():
    assert scan_imports("""
        const v = <div /* icon={require('./fake')} */>text</div>;
        const view = <div title="// not a comment" // icon={import('./also-fake')} />
            icon={require('./icon')}>text</div>;
        import './after';
        """) == ("./icon", "./after")


def test_generic_jsx_tag_resumes_code_after_self_closing_child():
    assert scan_imports("""
        const v = <div><Table<Row> /></div>; const load = () => import('./details');
        """) == ("./details",)
    assert scan_imports("""
        const view = <><Table<List<() => import('./types').Row> /* > */>
            rows={require('./rows')} /></>;
        import './after';
        """) == ("./types", "./rows", "./after")


def test_generic_jsx_without_a_named_closing_tag_is_not_a_regex():
    assert scan_imports("""
        const v = <Table<Row> />; const load = () => import('./details');
        const assertion = <List<Row>>require('./rows');
        """) == ("./details", "./rows")


def test_export_default_regex_is_not_an_import():
    assert scan_imports("""
        export default /require("internal")/;
        const ratio = obj.default / require('./divisor') / 2;
        import './after-regex';
        """) == ("./divisor", "./after-regex")


def test_require_accepts_only_a_literal_with_an_optional_trailing_comma():
    assert scan_imports("""
        require('./widget',);
        require(
            './multiline', // generated by the formatter
        );
        require('./concatenated' + suffix,);
        require('./extra-argument', value);
        obj.require('./member',);
        """) == ("./widget", "./multiline")


def test_hostile_input_finishes():
    subprocess.run(
        [
            sys.executable,
            "-c",
            r"""
from helmraiser.loop.script_imports import scan_imports
for text in ("'" * 200_000, r"\'" * 100_000, "`" * 200_000,
             "/" * 200_000, ("`" + "${") * 100_000, r"= /[ \/" * 50_000,
             "= <T> " * 50_000, "<>" * 100_000,
             "<><Table" + "<T" * 50_000 + ">" * 50_000 + " /></>"):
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


def test_resolver_uses_nearest_paths():
    resolver = ScriptResolver(
        {
            "lib/views/page.tsx",
            "lib/views/special.ts",
            "lib/views/blocked/page.ts",
            "lib/special.ts",
            "lib/tight/page.ts",
            "lib/views/views/page.ts",
            "lib/suffix/x.ts",
            "lib/tie/x.view.ts",
            "lib/tie/x.ts",
            "src/nested/app/local.ts",
            "root.ts",
        },
        {
            "tsconfig.json": b"""{"compilerOptions":{"paths":{
                "root": ["root"], "@/*": ["root"]
            }}}""",
            "tsconfig.app.json": b"""{
                // Keep this alias config independent of installed packages.
                "extends": "@missing/tsconfig",
                "compilerOptions": {
                    "baseUrl": "lib", /* targets from this file only */
                    "paths": {
                        "@/*": ["missing/*", "views/*",],
                        "@/special": ["special"],
                        "@/views/*": ["tight/*"],
                        "@/blocked/*": ["missing/*"],
                        "view/*.view": ["suffix/*"],
                        "view/*": ["tie/*"],
                        "./missing": ["special"],
                    },
                },
            }""",
            "src/nested/tsconfig.json": b"""{"compilerOptions":{"baseUrl":"app","paths":{
                "root": ["local"]
            }}}""",
            "src/nested/tsconfig.options.json": b'{"compilerOptions":{"strict":true}}',
            "src/empty/jsconfig.json": b'{"compilerOptions":{"paths":{}}}',
        },
    )
    assert list(
        resolver.targets(
            "src/index.ts",
            (
                "@/page.js",
                "@/special",
                "@/views/page",
                "@/blocked/page",
                "view/x.view",
                "view/x",
                "root",
                "./missing",
                "next",
                "@missing/tsconfig",
            ),
        )
    ) == [
        "lib/views/page.tsx",
        "lib/special.ts",
        "lib/tight/page.ts",
        "lib/suffix/x.ts",
        "lib/tie/x.ts",
        "root.ts",
    ]
    assert list(resolver.targets("src/nested/deep/index.jsx", ("root", "@/special"))) == [
        "src/nested/app/local.ts"
    ]
    assert list(resolver.targets("src/empty/index.ts", ("root",))) == []
    assert resolver.unparsed == set()


@pytest.mark.parametrize(
    "invalid",
    [
        None,
        b"\xff",
        b"[]",
        b'{"compilerOptions":null}',
        b'{"compilerOptions":{"paths":null}}',
        b'{"compilerOptions":{"baseUrl":0}}',
        b'{"compilerOptions":{"paths":{"**":[]}}}',
        b'{"compilerOptions":{"paths":{"x":"lib"}}}',
        b'{"compilerOptions":{"paths":{"x":[0]}}}',
        b'{"garbage":[,]}',
        b'{"garbage":[1,,]}',
        b'{"garbage":[1/* not a separator */2]}',
        b'{"garbage":NaN}',
        b'{"garbage":1+2}',
        b'{"garbage":"unterminated}',
        b"{} /* unfinished",
    ],
)
def test_resolver_reports_only_consulted_invalid_configs(invalid):
    resolver = ScriptResolver(
        {"root.ts"},
        {
            "tsconfig.json": invalid,
            "tsconfig.app.json": b'{"compilerOptions":{"paths":{"root":["root"]}}}',
            "src/jsconfig.json": invalid,
            "unrelated/tsconfig.json": invalid,
            "node_modules/tsconfig.json": invalid,
        },
    )
    assert list(resolver.targets("src/nested/app.ts", ("root",))) == ["root.ts"]
    assert list(resolver.targets("node_modules/app.ts", ())) == []
    assert resolver.unparsed == {"tsconfig.json", "src/jsconfig.json"}

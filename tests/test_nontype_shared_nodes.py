"""Retained links, competing roots and temporary rewiring in synthetic C code."""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path

import pytest

from stages.nontype.analysis import SharedNodes, analyze
from tests.test_nontype_analysis import CLI, database


def shapes(root: Path, body: str, helpers: str = "") -> list[SharedNodes]:
    cc = database(
        root,
        source="""
        #include <stdlib.h>
        typedef struct Node {
            int value;
            struct Node *left, *right;
        } Node;
        Node *fresh(void) { return calloc(1, sizeof(Node)); }
        """
        + helpers
        + """
        int main(int n, char **argv) {
           Node *a = fresh(), *b = fresh(), *c = fresh();
        """
        + body
        + """
        }
        """,
    )
    return [
        f
        for f in analyze(root, cc, families=("shared_nodes",))
        if isinstance(f, SharedNodes)
    ]


@pytest.mark.parametrize(
    "body",
    [
        "a->left=b; a->right=c; ++a->left->value;",
        "a->left=b; b->right=c; a->left=0; c->left=a;",
        "a->left=b; b->right=c; a->left=b->right; ++a->value; b->right=a;",
        "a->left=b; a->right=c; Node *tmp=a->left; a->left=c; a->right=tmp;",
        "a->left=c; b->right=c; a->left=0; ++c->value;",
        "a->left=c; b->right=c; return a->left->value+b->right->value;",
        "a->left=b; if(n>1) {b->left=c; return 1;} c->right=b;",
        "if(n>1) a->left=b; else b->right=a;",
        """
        struct Index { unsigned next; int count; } slots[2]={{1,0},{0,0}};
        ++slots[slots[1].next].count;
        return slots[0].count;
        """,
        "Node *items[4]; for(int i=0;i<4;i++) items[i]=fresh(); ++items[1]->value;",
        """
        Node *items[2] = {b,c}; int top=2;
        a->left=items[--top]; a->right=items[--top]; ++a->left->value;
        """,
        """
        Node *x=a;
        while (x) { Node *next=x->right; x->right=0; x=next; }
        """,
        """
        Node *root=a;
        for(int i=0;i<n;i++){
            Node *last=root;
            while(last->right) last=last->right;
            last->right=fresh(); root=root->right;
        }
        """,
    ],
)
def test_trees_moves_and_temporary_or_immutable_aliases(
    tmp_path: Path, body: str
) -> None:
    assert shapes(tmp_path, body) == []


def test_overwrite_and_return_through_helpers(tmp_path: Path) -> None:
    assert (
        shapes(
            tmp_path,
            """
        a->left=b; b->right=c;
        Node *d=fresh();
        d->left=turn(a);
        ++d->left->value;
        detach(b); a->left=b; move(d,a); ++b->value;
        """,
            """
        Node *turn(Node *p) {
           Node *q=p->left;
           p->left=q->right;
           q->right=p;
           return q;
        }
        void detach(Node *p) { p->right=0; }
        void move(Node *x, Node *y) { x->left=y->left; y->left=0; }
        """,
        )
        == []
    )


def test_helper_clear_breaks_chain_before_reversing(tmp_path: Path) -> None:
    assert (
        shapes(
            tmp_path,
            "set(a,b); detach(a); set(b,a); ++a->value;",
            """
        void set(Node *p, Node *child) { p->right=child; }
        void detach(Node *p) { p->right=0; }
        """,
        )
        == []
    )


def test_multiple_cycles_are_distinct_for_the_same_type(tmp_path: Path) -> None:
    results = shapes(
        tmp_path,
        """
        Node *d=fresh();
        link(a,b); link(b,a);
        c->left=d; d->right=c;
        """,
        "void link(Node *p,Node *q) { p->left=q; }",
    )
    assert [r.kind for r in results] == ["cycle", "cycle"]
    assert {frozenset(r.bindings) for r in results} == {
        frozenset({"a.left", "b.left"}),
        frozenset({"c.left", "d.right"}),
    }


def test_cycle_through_anonymous_member_and_its_container(tmp_path: Path) -> None:
    [result] = shapes(
        tmp_path,
        """
        struct Owner { struct Cell *cell; } box;
        struct Cell { union { int tag; struct Owner *parent; }; } entry;
        box.cell=&entry; entry.parent=&box;
        """,
    )
    assert result.kind == "cycle"
    assert set(result.bindings) == {"entry.parent", "box.cell"}


def test_dag_observed_before_teardown(tmp_path: Path) -> None:
    [result] = shapes(
        tmp_path,
        """
        a->left=c; b->right=c;
        ++a->left->value;
        int value=b->right->value;
        a->left=0; b->right=0;
        free(c); free(a); free(b);
        return value;
        """,
    )
    assert result.kind == "sharing"
    assert set(result.bindings) == {"a.left", "b.right"}
    assert len(result.evidence) == 3


def test_shared_chain_and_repeated_stores(tmp_path: Path) -> None:
    [result] = shapes(
        tmp_path,
        """
        Node *roots[8];
        for(int i=0;i<8;i++) roots[i]=c;
        roots[4]->value=7;
        return roots[5]->value;
        """,
    )
    assert result.kind == "sharing"
    assert result.bindings[0] == "roots[i]"


def test_constructor_installs_a_returned_value(tmp_path: Path) -> None:
    [result] = shapes(
        tmp_path,
        """
        Node *p=append(a); a->right=p; touch(a->left);
        """,
        """
        Node *append(Node *r) {
            Node *p=fresh(); r->left=p; return p;
        }
        void touch(Node *p) { ++p->value; }
        """,
    )
    assert result.kind == "sharing"
    assert set(result.bindings) == {"a.left", "a.right"}


def test_cached_endpoints_and_interleaved_removal(tmp_path: Path) -> None:
    [result] = shapes(
        tmp_path,
        """
        Node *first=a, *last=a;
        for(int i=0;i<n;i++) {
            Node *tmp=fresh();
            last=last->right=tmp;
            if(i%2) { tmp=first; first=first->right; free(tmp); }
        }
        """,
    )
    assert result.kind == "endpoints"
    assert result.bindings == ("first", "last")


def test_secondary_index_via_output_parameter_and_erased_store(tmp_path: Path) -> None:
    (tmp_path / "table.h").write_text("""
        typedef struct { void *entry; } Cell;
        typedef struct { Cell *cells; } Table;
        void put(Table*, void*);
    """)
    cc = database(
        tmp_path,
        library="""
        #include "table.h"
        static Cell *select_cell(Table *table) { return table->cells + 1; }
        static void locate(Table *table, Cell **out) { *out=select_cell(table); }
        void put(Table *table, void *value) {
            Cell *cell; locate(table,&cell); cell->entry=value;
        }
        """,
        client="""
        #include "table.h"
        struct Row { int value; };
        int main(void) {
            struct Row rows[2]={0};
            Cell data[2]={0}; Table table={data};
            put(&table,&rows[0]);
            rows[0].value++;
            return ((struct Row*)data[1].entry)->value;
        }
        """,
    )
    results = analyze(tmp_path, cc, families=("shared_nodes",))
    [result] = results
    assert isinstance(result, SharedNodes)
    assert result.kind == "sharing"
    assert set(result.bindings) == {"rows[0]", "table.cells[*].entry"}
    assert results == [f for f in analyze(tmp_path, cc) if f.family == "shared_nodes"]
    args = [
        sys.executable,
        CLI,
        tmp_path,
        "--compile-commands",
        cc,
        "--family",
        "shared_nodes",
    ]
    output = subprocess.check_output(args, text=True)
    assert "Bindings: rows[0], table.cells[*].entry" in output
    assert json.loads(subprocess.check_output([*args, "--json"]))[
        "findings"
    ] == json.loads(json.dumps([asdict(result)]))

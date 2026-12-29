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


@pytest.mark.parametrize("step", ["i++", "i += 1", "++i"])
def test_shared_chain_and_repeated_stores(tmp_path: Path, step: str) -> None:
    [result] = shapes(
        tmp_path,
        f"""
        Node *roots[8];
        for(int i=0;i<8;{step}) roots[i]=c;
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
    assert set(result.bindings) == {"rows[0]", "table.cells[1].entry"}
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
    assert "Bindings: rows[0], table.cells[1].entry" in output
    assert json.loads(subprocess.check_output([*args, "--json"]))[
        "findings"
    ] == json.loads(json.dumps([asdict(result)]))


def test_retained_field_and_output_owner_in_a_shared_header(tmp_path: Path) -> None:
    (tmp_path / "cache.h").write_text("""
        #include <stdlib.h>
        typedef struct Item { int id; struct Item *next; } Item;
        typedef struct { const void *view; } Slot;
        typedef struct { Slot *slots; } Cache;
        int install(Cache *, const void *);
        static inline void add(Cache *cache, Item **head) {
            Item *item = malloc(sizeof *item);
            if (!item) return;
            item->id = 7;
            if (!install(cache, &item->id)) { free(item); return; }
            item->next = *head;
            *head = item;
        }
    """)
    cc = database(
        tmp_path,
        library="""
        #include "cache.h"
        Slot *lookup(Cache *c) { return &c->slots[0]; }
        int install(Cache *c, const void *v) { lookup(c)->view = v; return 1; }
        void other(Cache *c, Item **list) { add(c, list); }
        """,
        client="""
        #include "cache.h"
        void other(Cache *, Item **);
        int main(void) {
            Slot slots[1] = {0}; Cache c = {slots}; Item *list = NULL;
            add(&c, &list);
            other(&c, &list);
        }
        """,
    )
    [result] = analyze(tmp_path, cc, families=("shared_nodes",))
    assert result.kind == "retained_field"
    assert result.bindings == ("item.id", "cache.slots[0].view", "*head")
    assert {e.location.file for e in result.evidence} == {"cache.h"}
    assert [e.location.line for e in result.evidence] == [8, 11, 13]


@pytest.mark.parametrize(
    "capture",
    [
        "int *alias = &node->value; hold(c, alias);",
        "hold(c, field(node));",
        "store(c, node);",
        "if (flag) c->view = &node->value;",
    ],
)
def test_borrow_into_returned_allocation(tmp_path: Path, capture: str) -> None:
    [result] = shapes(
        tmp_path,
        "Cache cache; Node *owner = make(&cache, n);",
        """
        typedef struct { const int *view; } Cache;
        void hold(Cache *c, const int *i) { c->view = i; }
        int *field(Node *p) { return &p->value; }
        void store(Cache *c, Node *p) { c->view = &p->value; }
        Node *make(Cache *c, int flag) {
            Node *node = fresh();
        """
        + capture
        + """
            return node;
        }
        """,
    )
    assert result.kind == "retained_field"
    assert result.bindings == ("node.value", "c.view", "return")


def test_borrow_and_owner_retained_by_distinct_records(tmp_path: Path) -> None:
    [result] = shapes(
        tmp_path,
        "Cache cache; init(&cache, a);",
        """
        typedef struct { int *view; } Cache;
        void init(Cache *c, Node *list) {
            Node *node = fresh();
            c->view = &node->value;
            list->left = node;
        }
        """,
    )
    assert result.kind == "retained_field"
    assert result.bindings == ("node.value", "c.view", "list.left")


def test_separate_fields_retained_across_the_same_transfer(tmp_path: Path) -> None:
    results = shapes(
        tmp_path,
        "Views v; Pair *p = make(&v);",
        """
        typedef struct { int key; Node data; } Pair;
        typedef struct { const int *key; const Node *data; } Views;
        Pair *make(Views *v) {
            Pair *p = calloc(1, sizeof *p);
            v->key = &p->key;
            v->data = &p->data;
            return p;
        }
        """,
    )
    assert [r.bindings for r in results] == [
        ("p.key", "v.key", "return"),
        ("p.data", "v.data", "return"),
    ]


@pytest.mark.parametrize(
    "actions",
    [
        "c->view = &p->value; *out = p;",
        "c->view = &items[0].value; *out = items;",
        "read_value(&node->value); *out = node;",
        "Cache local; local.view = &node->value; *out = node;",
        "c->view = &node->value; *out = fresh();",
        "*out = node; c->view = &(*out)->value;",
        "if (flag) c->view = &node->value; else *out = node;",
        "c->view = &node->value; clear(c); *out = node;",
        "c->view = &node->value; *out = node; c->view = &p->value;",
        "c->view = &node->value; *out = node; *out = NULL;",
        "c->view = &node->value; *out = node; *out = fresh();",
        "c->view = &node->value; *out = node; free(node);",
    ],
)
def test_no_surviving_borrow_across_owner_transfer(
    tmp_path: Path, actions: str
) -> None:
    assert (
        shapes(
            tmp_path,
            "Cache cache; Node *out; init(&cache, a, b, &out, n);",
            """
        typedef struct { const int *view; } Cache;
        int read_value(const int *i) { return *i; }
        void clear(Cache *c) { c->view = NULL; }
        void init(Cache *c, Node *p, Node *items, Node **out, int flag) {
            Node *node = fresh();
        """
            + actions
            + "}",
        )
        == []
    )


@pytest.mark.parametrize("address", ["&data[i]", "data + (i)", "i + data", "&i[data]"])
def test_indexed_addresses_and_element_uses(tmp_path: Path, address: str) -> None:
    [result] = shapes(
        tmp_path,
        f"""
        int i = n % 2;
        Node data[2] = {{0}};
        a->left = {address};
        ++data[i].value;
        """,
    )
    assert result.kind == "sharing"
    assert set(result.bindings) == {"data[i]", "a.left"}


def test_distinct_indices_across_helper_calls(tmp_path: Path) -> None:
    [result] = shapes(
        tmp_path,
        """
        Node data[3]={0};
        a->left=at(data,0);
        b->right=at(data,1);
        (*(data+1)).value++;
        """,
        "Node *at(Node *x, int index) { return x+index; }",
    )
    assert set(result.bindings) == {"data[1]", "b.right"}


@pytest.mark.parametrize(
    ("step", "access"),
    [
        ("i++", "++data[i].value"),
        ("++i", "++at(data,i)->value"),
        ("i += 1", "++data[i].value"),
        ("--i", "++data[i].value"),
        ("i -= 1", "++at(data,i)->value"),
    ],
)
def test_index_update_distinguishes_old_and_new_positions(
    tmp_path: Path, step: str, access: str
) -> None:
    assert (
        shapes(
            tmp_path,
            f"""
            Node data[3]={{0}};
            int i=1;
            a->left=data+i;
            {step};
            {access};
            """,
            "Node *at(Node *data, int i) { return &data[i]; }",
        )
        == []
    )


def test_index_update_keeps_stored_alias(tmp_path: Path) -> None:
    [result] = shapes(
        tmp_path,
        """
        Node data[3]={0};
        int i=0;
        a->left=data+i;
        ++i;
        ++a->left->value;
        """,
    )
    assert result.kind == "sharing"
    assert set(result.bindings) == {"data[i]", "a.left"}


def test_unused_positions_and_one_past_end(tmp_path: Path) -> None:
    assert (
        shapes(
            tmp_path,
            """
        Node data[4]={0};
        set_bounds(a,data,4);
        change(&data[3]);
        """,
            """
        void set_bounds(Node *r, Node *p, int length) {
            r->left = p + length;
            r->right = &p[length];
        }
        void change(Node *p) { ++p->value; }
        """,
        )
        == []
    )


@pytest.mark.parametrize(
    "choice",
    [
        "if(n>1) a->left=b; else a->left=c;",
        "if(n>1) a->left=c; else a->left=b;",
        "if(n>1) a->left=b; else abort();",
        "if(n>1) return 0; else a->left=b;",
        "if(n>1) a->left=b; else { if(n==1) abort(); return 0; }",
        "a->left=b; if(n>1) a->left=0;",
        "a->left=n>1 ? b : c;",
        "a->left=n>1 ? 0 : b;",
    ],
)
def test_either_live_branch_can_complete_a_later_cycle(
    tmp_path: Path, choice: str
) -> None:
    [result] = shapes(tmp_path, choice + " b->right=a;")
    assert result.kind == "cycle"
    assert set(result.bindings) == {"a.left", "b.right"}


@pytest.mark.parametrize(
    "effect",
    [
        "if(k) ++x->value; else ++y->value;",
        "if(!k) ++y->value; else ++x->value;",
        "if(k) ++x->value; else *y=(Node){0};",
    ],
)
def test_equal_link_states_keep_possible_writes(tmp_path: Path, effect: str) -> None:
    [result] = shapes(
        tmp_path,
        "a->left=c; b->right=c; edit(a,c,n>1);",
        f"void edit(Node *x, Node *y, int k) {{ {effect} }}",
    )
    assert result.kind == "sharing"
    assert "edit" in result.evidence[-1].detail


@pytest.mark.parametrize(
    "effect",
    [
        "if(k) x->left=y; else x->left=z;",
        "if(!k) x->left=z; else x->left=y;",
        "if(k) { x->left=y; return; } x->left=z;",
        "x->left=k ? y : z;",
    ],
)
def test_helper_alternatives_reach_the_caller(tmp_path: Path, effect: str) -> None:
    [result] = shapes(
        tmp_path,
        "choose(a,c,b,n>1); b->right=a;",
        f"void choose(Node *x,Node *y,Node *z,int k) {{ {effect} }}",
    )
    assert result.kind == "cycle"
    assert set(result.bindings) == {"a.left", "b.right"}


def test_helper_return_alternatives_reach_an_assignment(tmp_path: Path) -> None:
    [result] = shapes(
        tmp_path,
        "Node *link=choose(c,b,n>1); a->left=link; b->right=a;",
        "Node *choose(Node *x,Node *y,int k) { return k ? x : y; }",
    )
    assert result.kind == "cycle"
    assert set(result.bindings) == {"a.left", "b.right"}


@pytest.mark.parametrize("effect", ["x->left=0", "free(x)"])
def test_conditional_clear_or_release_keeps_the_other_path(
    tmp_path: Path, effect: str
) -> None:
    [result] = shapes(
        tmp_path,
        "a->left=b; if(maybe(a,n>1)) return 0; b->right=a;",
        f"int maybe(Node *x, int k) {{ if(k) {{ {effect}; }} return k; }}",
    )
    assert result.kind == "cycle"


@pytest.mark.parametrize(
    "body",
    [
        "if(n>1) {a->left=b; abort();} else a->left=c; b->right=a;",
        "if(n>1) a->left=b; else { b->right=c; } c->left=a;",
        "if(n>1) a->left=b; else a->right=b; ++b->value;",
        "if(n>1) a->left=b; else b->left=c; a->left=c; b->right=a;",
        "choose(n,a,b); ++a->value;",
    ],
)
def test_exclusive_links_do_not_combine(tmp_path: Path, body: str) -> None:
    assert (
        shapes(
            tmp_path,
            body,
            """
        void choose(int test, Node *x, Node *y) {
            if (test) x->left=y;
            else y->right=x;
        }
        """,
        )
        == []
    )


def test_primary_mutation_and_distinct_secondary_sites(tmp_path: Path) -> None:
    [result] = shapes(
        tmp_path,
        """
        Node data[2]={0};
        unrelated(a);
        retain(b,data);
        later(b,data);
        """,
        """
        void unrelated(Node *x) { x->value=7; }
        void retain(Node *owner, Node *items) {
            items[0].value=1;
            owner->left=items+0;
            for(int i=0;i<3;i++) ++items[0].value;
            ++items[0].value;
            owner->left=&items[1];
            items[1].value++;
        }
        void later(Node *owner, Node *items) {
            items[0].value=2;
            owner->right=items+0;
        }
        """,
    )
    assert set(result.bindings) == {"items[0]", "owner.left"}
    assert [e.location.function for e in result.evidence] == ["retain"] * 5 + ["later"]
    assert "items[1]" in result.evidence[3].detail
    assert "owner.right" in result.evidence[5].detail

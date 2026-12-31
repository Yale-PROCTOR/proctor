"""Pointer identity on rejection and consuming a borrowed iteration result."""

from pathlib import Path

import pytest

from stages.nontype.analysis import analyze
from tests.test_nontype_analysis import database


def test_duplicate_via_match_output_and_later_defined_helper(tmp_path: Path) -> None:
    cc = database(
        tmp_path,
        source="""
        #include <stdlib.h>
        struct Set { void *item; };
        int keep(struct Set *, void *, void **);
        void *find_or_add(struct Set *s, void *item) {
            void *match;
            int accepted = keep(s, item, &match);
            return accepted ? item : match;
        }
        void *lookup(struct Set *s) { return s->item; }
        int keep(struct Set *s, void *item, void **found) {
            void *old = lookup(s);
            if (old) { *found = old; return 0; }
            s->item = item;
            return 1;
        }
        int main(void) {
            struct Set s = {malloc(5)};
            char *candidate = malloc(5);
            void *result = find_or_add(&s, candidate);
            if (result != candidate) free(candidate);
            free(s.item);
        }
        """,
    )
    [finding] = analyze(tmp_path, cc, families=("ownership_transfer",))
    assert (finding.kind, finding.bindings) == ("rejection", ("main.candidate",))
    assert [e.location.function for e in finding.evidence] == [
        "main",
        "main",
        "keep",
        "find_or_add",
        "main",
    ]


@pytest.mark.parametrize(
    ("use", "expected"),
    [
        ("if (p == put(&s, p)) observe(p); else free(p);", ["rejection"]),
        ("if (install(&s, p) != p) free(p);", ["rejection"]),
        ("if (try_put(&s, p) != p) free(p);", []),
        ("if (!put(&s, p)) free(p);", []),
        ("if (put(&s, p) != p) observe(p);", []),
        ("if (put(&s, p) != p) free(other);", []),
        ("if (put(&s, p) != other) free(p);", []),
        ("if (select_value(&s, p) != p) free(p);", []),
        ("if (!accept(&s, p)) free(p);", []),
    ],
)
def test_rejection_requires_matching_return_store_and_cleanup(
    tmp_path: Path, use: str, expected: list[str]
) -> None:
    cc = database(
        tmp_path,
        source="""
        #include <stdlib.h>
        struct Set { char *item; };
        void observe(char *);
        char *put(struct Set *s, char *p) {
            if (s->item) return s->item;
            s->item = p;
            return p;
        }
        char *install(struct Set *s, char *p) {
            if (s->item) return s->item;
            s->item = p;
            return s->item;
        }
        char *try_put(struct Set *s, char *p) {
            if (s->item) return NULL;
            s->item = p;
            return p;
        }
        char *select_value(struct Set *s, char *p) { return s->item ? s->item : p; }
        int accept(struct Set *s, char *p) {
            if (s->item) return 0;
            s->item = p;
            return 1;
        }
        int main(void) {
            struct Set s = {malloc(5)};
            char *p = malloc(5), *other = malloc(5);
        """
        + use
        + "free(s.item); }",
    )
    assert [
        f.kind for f in analyze(tmp_path, cc, families=("ownership_transfer",))
    ] == expected


@pytest.mark.parametrize(
    ("source", "detach", "consume", "expected"),
    [
        ("it->slots[i]", "", "release(it.value);", ["iteration"]),
        ("it->slots[i]", "", "observe(it.value);", []),
        ("it->slots[i]", "", "free(other.value);", []),
        ("it->slots[i]", "", "free(prior);", []),
        ("it->slots[i]", "", "it.value = malloc(5); free(it.value);", []),
        ("it->slots[i]", "", "clear(&it.slots[0]); free(it.value);", []),
        ("it->slots[i]", "it->slots[i].p = NULL;", "free(it.value);", []),
        ("it->slots[i]", "clear(&it->slots[i]);", "free(it.value);", []),
        ("it->slots[i]", "reset(&it->slots[i].p);", "free(it.value);", []),
        ("{malloc(1)}", "", "free(it.value);", []),
    ],
)
def test_consumed_iteration_result_requires_an_attached_source(
    tmp_path: Path, source: str, detach: str, consume: str, expected: list[str]
) -> None:
    cc = database(
        tmp_path,
        source=f"""
        #include <stdlib.h>
        typedef struct {{ char *p; }} Slot;
        typedef struct {{ Slot *slots; int n; char *value; }} Iter;
        void observe(char *);
        void release(char *v) {{ free(v); }}
        void clear(Slot *slot) {{ slot->p = NULL; }}
        void reset(char **p) {{ *p = 0; }}
        int advance(Iter *it) {{
            if (it->n) return 0;
            int i = it->n++;
            Slot entry = {source};
            it->value = entry.p;
            {detach}
            return 1;
        }}
        int main(void) {{
            Slot slot = {{malloc(3)}};
            Iter it = {{&slot}}, other = {{0}};
            char *prior = it.value;
            while (advance(&it)) {{ {consume} }}
        }}
        """,
    )
    issues = analyze(tmp_path, cc, families=("ownership_transfer",))
    assert [f.kind for f in issues] == expected
    if expected:
        assert issues[0].bindings == ("advance.value",)
        assert issues[0].evidence[-1].location.function == "main"

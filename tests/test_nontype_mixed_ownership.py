"""Command-line storage in collections of owned pointers."""

from pathlib import Path

import pytest

from stages.nontype.analysis import analyze
from tests.test_nontype_analysis import database


@pytest.mark.parametrize("borrow", ["(char *)args", "args[i]"])
def test_process_arguments_share_released_table_slots(
    tmp_path: Path, borrow: str
) -> None:
    cc = database(
        tmp_path,
        src="""
        #include <stdlib.h>
        int main(int count, char *args[]) {
            char **table = malloc((count + 1) * sizeof *table);
            for (int i = 0; i < count; ++i) table[i] = BORROW;
            table[count] = malloc(16);
            free(table[count]);
            free(table);
        }
        """.replace("BORROW", borrow),
    )
    [finding] = analyze(tmp_path, cc, families=("mixed_ownership",))
    assert finding.bindings == ("main.table[]",)
    assert "argument" in finding.evidence[0].detail
    assert [step.location.line for step in finding.evidence] == [5, 6, 7]


def test_process_arguments_registered_through_output_slot(tmp_path: Path) -> None:
    cc = database(
        tmp_path,
        src="""
        #include <stdlib.h>
        void add(char ***slot, int index, char *data) { (*slot)[index] = data; }
        void drop(char **table, int index) { free(table[index]); }
        int main(int count, char **args) {
            char **items = malloc(2 * sizeof *items);
            add(&items, 0, args[0]);
            add(&items, 1, malloc(4));
            drop(items, 1);
            free(items);
        }
        """,
    )
    [finding] = analyze(tmp_path, cc, families=("mixed_ownership",))
    assert finding.bindings == ("main.items[]",)
    assert finding.evidence[-1].location.function == "drop"


def test_shared_record_registration_and_guarded_release(tmp_path: Path) -> None:
    cc = database(
        tmp_path,
        src="""
        #include <stdlib.h>
        struct Slot { char *bytes; int owned; };
        void store(struct Slot *slots, int n, char *value, int owned) {
            slots[n] = (struct Slot){value, owned};
        }
        void borrow(struct Slot *slots, char *p) { store(slots, 0, p, 0); }
        int main(int count, char **args) {
            struct Slot slots[2];
            borrow(slots, *args);
            store(slots, 1, malloc(8), 1);
            for (int i = 0; i < 2; i++) if (slots[i].owned) free(slots[i].bytes);
        }
        """,
    )
    [finding] = analyze(tmp_path, cc, families=("mixed_ownership",))
    assert finding.bindings == ("Slot.bytes",)


def test_separate_argument_views_and_owners(tmp_path: Path) -> None:
    cc = database(
        tmp_path,
        src="""
        #include <stdlib.h>
        struct Slot { char *bytes; };
        struct Owned { struct Slot entry; };
        void observe(char *s);
        void put(char **entries, char *p) { entries[0] = p; }
        void destroy(char **entries) { free(entries[0]); }
        int main(int count, char **args) {
            struct Slot fixed[] = {{args[0]}};
            struct Owned owner = {{malloc(2)}};
            observe(fixed[0].bytes);
            free(owner.entry.bytes);
            char **views = malloc(2 * sizeof *views);
            char *owned[1];
            put(owned, malloc(8));
            put(views, args[0]);
            views[1] = owned[0];
            observe(views[count % 2]);
            free(views);
            destroy(owned);
            char *borrowed[] = {args[0], NULL};
            free(borrowed[1]);
        }
        """,
    )
    assert analyze(tmp_path, cc, families=("mixed_ownership",)) == []

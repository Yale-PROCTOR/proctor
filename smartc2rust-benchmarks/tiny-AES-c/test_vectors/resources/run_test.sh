#!/bin/bash

# Reformed test cases

failed=0

ACTUAL_DIR="actual"
EXPECTED_DIR="expected"
RESULTS_DIR="flow_results"

rm -rf "${ACTUAL_DIR}"
mkdir -p "${ACTUAL_DIR}"
mkdir -p "${RESULTS_DIR}"

# ---------------- Test 1: AES256 ----------------
test_num=1
echo "Test ${test_num} started"

output_file="${ACTUAL_DIR}/test${test_num}_output.log"
expected_file="${EXPECTED_DIR}/test${test_num}_output.log"
success_log="${RESULTS_DIR}/test${test_num}_success.log"
fail_log="${RESULTS_DIR}/test${test_num}_fail.log"

test_failed=0

if [ ! -f "${expected_file}" ]; then
    echo "AES test case ${test_num} failed: expected file '${expected_file}' not found" > "${fail_log}"
    echo "Test ${test_num} failed" >&2
    test_failed=1
else
    ./test_t1.elf > "${output_file}" 2>&1

    line_num=0
    failure_details=""
    while IFS= read -r expected_line; do
        line_num=$((line_num + 1))
        [ -z "$expected_line" ] && continue
        actual_line=$(sed -n "${line_num}p" "${output_file}")
        if [[ ! "$actual_line" == "$expected_line"* ]]; then
            test_failed=1
            failure_details="${failure_details}Line ${line_num} does not match\nExpected: ${expected_line}\nActual: ${actual_line}\n\n"
        fi
    done < "${expected_file}"
fi

if [ ${test_failed} -eq 0 ]; then
    echo "Test ${test_num} passed"
    echo "AES test case ${test_num} with args 'aes256' passed successfully" > "${success_log}"
    cat "${output_file}" >> "${success_log}"
else
    echo "Test ${test_num} failed" >&2
    {
        echo -e "AES test case ${test_num} with args 'aes256' failed:"
        echo -e "${failure_details}"
        echo "--- actual output ---"
        [ -f "${output_file}" ] && cat "${output_file}"
    } > "${fail_log}"
    failed=1
fi

echo "Test ${test_num} ended"

exit $failed

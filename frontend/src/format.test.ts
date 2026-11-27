import { describe, expect, it } from "vitest";
import { valueWithUnit } from "./format";

// The same cases as tests/summarize/test_markdown.py: both renderers follow one rule.
describe("valueWithUnit", () => {
  it.each([
    ["44 basis points", "bps", "44 basis points"],
    ["40 bps", "basis points", "40 bps"],
    ["1.74", "%", "1.74%"],
    ["10.5%", "percent", "10.5%"],
    ["21%", "%", "21%"],
    ["₹1,234 crore", "₹ crore", "₹1,234 crore"],
    ["Rs 90,000 crores", "Rs crore", "Rs 90,000 crores"],
    ["₹5,000 Cr", "₹ crore", "₹5,000 Cr"],
    ["$928 mn", "$ million", "$928 mn"],
    ["4.18 per cent", "%", "4.18 per cent"],
    ["INR8.3", "INR per share", "INR8.3 per share"],
    ["5.2", "$ bn", "5.2 $ bn"],
    ["19.32", "INR", "19.32 INR"],
    ["1,234", "", "1,234"],
  ])("%s + %s -> %s", (value, unit, shown) => {
    expect(valueWithUnit(value, unit)).toBe(shown);
  });
});

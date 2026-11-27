import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { company, maruti } from "../test/fixtures";
import { CompanyList } from "./CompanyList";

describe("CompanyList", () => {
  it("lists companies with sector, latest quarter and tone, or why there is no summary", () => {
    render(<CompanyList companies={[company(), maruti]} selectedId={1} newIds={new Set()} onSelect={vi.fn()} />);

    const hdfc = screen.getByRole("button", { name: /HDFC Bank Ltd/ });
    expect(hdfc).toHaveTextContent("Banking");
    expect(hdfc).toHaveTextContent("Q2 FY27");
    expect(hdfc).toHaveTextContent("positive");
    expect(hdfc).toHaveAttribute("aria-current", "true");
    expect(screen.getByRole("button", { name: /Maruti/ })).toHaveTextContent("No summary: skipped");
  });

  it("selects a company on click", async () => {
    const onSelect = vi.fn();
    render(<CompanyList companies={[company(), maruti]} selectedId={1} newIds={new Set()} onSelect={onSelect} />);
    await userEvent.click(screen.getByRole("button", { name: /Maruti/ }));
    expect(onSelect).toHaveBeenCalledWith(5);
  });

  it("shows a dot on companies with a new summary", () => {
    render(<CompanyList companies={[company(), maruti]} selectedId={1} newIds={new Set([5])} onSelect={vi.fn()} />);
    expect(screen.getByRole("button", { name: /Maruti/ })).toContainElement(
      screen.getByLabelText("new summary"),
    );
  });

  it("marks companies whose latest summary is a fallback model's", () => {
    render(
      <CompanyList
        companies={[company({ latest_fallback: true }), maruti]}
        selectedId={1}
        newIds={new Set()}
        onSelect={vi.fn()}
      />,
    );
    expect(screen.getByRole("button", { name: /HDFC Bank Ltd/ })).toHaveTextContent("fallback");
    expect(screen.getByRole("button", { name: /Maruti/ })).not.toHaveTextContent("fallback");
  });
});

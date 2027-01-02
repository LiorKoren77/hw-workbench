// src/components/layout/HelpSplash.tsx
import { useEffect, useRef } from "react";

interface Capability {
  title: string;
  tool: string;
  text: string;
  prompts: string[];
}

const CAPABILITIES: Capability[] = [
  {
    title: "Generate the SoC top level",
    tool: "soc_generator",
    text: "Builds rtl/soc_top.sv from spec/soc_spec.json (blocks, clocks, address map) and the bus protocols.",
    prompts: [
      "Regenerate the SoC top level from the spec and lint it.",
      "Make the RAM 128 KB in the spec (size and the KB parameter), regenerate the top level and lint it.",
    ],
  },
  {
    title: "Write or change RTL",
    tool: "write_file · edit_file",
    text: "Writes new SystemVerilog modules or edits existing ones, then lints them. Constructs that could run code on the server ($system, DPI, file I/O) are refused.",
    prompts: [
      "Write a 4-bit up/down counter with synchronous reset in rtl/counter.sv, then lint it.",
      "Add an output to axi_ram that counts the accepted writes, then lint it.",
    ],
  },
  {
    title: "Lint the RTL",
    tool: "verilator_lint",
    text: "Runs Verilator lint over the RTL and explains or fixes the warnings it reports.",
    prompts: ["Lint all the RTL and explain each warning in one line."],
  },
  {
    title: "Simulate with Verilator + cocotb",
    tool: "verilator_sim",
    text: "Runs the cocotb testbench, reports pass/fail per test, line, branch and toggle coverage, and a waveform.",
    prompts: ["Run the simulation and summarize the test results and coverage."],
  },
  {
    title: "Write tests",
    tool: "write_test · write_file",
    text: "Reads the RTL and writes new self-checking cocotb tests, then runs them.",
    prompts: ["Write a cocotb test that runs a program on the processor: it prints the first 10 prime numbers. Then run it."],
  },
  {
    title: "Close coverage",
    tool: "cocotb-coverage-closure skill",
    text: "Measures a baseline, triages the uncovered lines and branches, adds tests (never weakens existing ones) and reports the final numbers.",
    prompts: ["Close the line and branch coverage gaps in the RTL by adding new cocotb tests."],
  },
  {
    title: "Prove two designs equivalent",
    tool: "formal-equivalence skill · bsc_compile · formal_check",
    text: "Compiles a Bluespec design with bsc and proves its Verilog behaves like a hand-written one on every cycle (SymbiYosys), or shows the first cycle where they differ.",
    prompts: [
      "Compile bh/GCD.bs and prove that bsc's mkGCD is equivalent to the hand-written formal/gcd_hand.v, using formal/eq_gcd.sv.",
    ],
  },
];

interface HelpSplashProps {
  onClose: () => void;
  /** Put an example prompt in the chat box (the user still presses Send). */
  onPickPrompt: (prompt: string) => void;
}

export function HelpSplash({ onClose, onPickPrompt }: HelpSplashProps) {
  const closeRef = useRef<HTMLButtonElement | null>(null);

  // The focus goes back to where it was when the dialog closes.
  useEffect(() => {
    const before = document.activeElement;
    closeRef.current?.focus();
    return () => {
      if (before instanceof HTMLElement) before.focus();
    };
  }, []);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && onClose();
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  return (
    <div className="help-backdrop" onClick={onClose}>
      <div
        className="help-dialog"
        role="dialog"
        aria-modal="true"
        aria-labelledby="help-title"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="help-header">
          <h2 id="help-title">What the agent can do</h2>
          <button ref={closeRef} className="help-close" onClick={onClose} aria-label="Close help">
            ✕
          </button>
        </div>
        <p className="help-lead">
          Chat with the agent on the right. It works on the files in the workspace through a fixed
          set of tools. Click an example to put it in the chat box, then press Send.
        </p>

        <div className="help-grid">
          {CAPABILITIES.map((cap) => (
            <section key={cap.title} className="help-card">
              <h3>{cap.title}</h3>
              <code className="help-tool">{cap.tool}</code>
              <p>{cap.text}</p>
              {cap.prompts.map((p) => (
                <button key={p} className="help-prompt" onClick={() => onPickPrompt(p)}>
                  “{p}”
                </button>
              ))}
            </section>
          ))}
        </div>

        <p className="help-footer">
          The Tools pane runs lint and simulation directly, without the agent. The agent has no
          shell or web access, and the public demo has a daily limit on agent requests.
        </p>
      </div>
    </div>
  );
}

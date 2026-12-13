// SPDX-License-Identifier: GPL-3.0-or-later
// SPDX-FileCopyrightText: 2026 Paul R. Decker

#pragma once

#include <cstdio>
#include <string_view>

// =============================================================================
// bench_guard.hpp - the transmit gate of modem_ale_2g_tx_live (the retired live station used it too)
// =============================================================================
// These tools play audio into an output device. They have NO PTT, NO CAT and no rig-keying
// path of any kind, and none may be added: keying is a VOX lead tone into the audio device,
// so the tool does not key a NAMED radio - it keys WHATEVER RADIO HEARS THE AUDIO IT PLAYS.
// The output device is therefore the only thing between a run and an unintended emission,
// and the system default output is not a safe answer to that.
//
// WHAT CHANGED, AND WHY. This guard was written for bench use only: it allowed the VB-Audio
// virtual cable and nothing else, with --allow-real-audio-device as an escape hatch, and it
// said never to run against the station radios. That was right while the cable was the only
// destination. It now has to permit ONE real device on purpose - the transmitter of a
// station making a deliberate, authorised transmission - without becoming a tool that will
// key whatever is plugged in. So there are now three ways through it, in order of how much
// they are trusted:
//
//   RECEIVE-ONLY   no --output at all. Nothing can be played, so there is nothing to guard.
//                  Always allowed - a listening station must not need a transmit permission.
//                  (It used to be REFUSED: an empty device name is not a cable name, so a
//                  receive-only run was rejected before it ever opened its capture device.)
//
//   BENCH CABLE    the output device name contains "CABLE". The virtual cable reaches no
//                  antenna, so a bench run needs no arming. Unchanged.
//
//   ARMED DEVICE   --transmit AND --transmit-device <exact name> equal to --output. This is
//                  a positive authorisation naming the one device the operator intends to
//                  key, not a bypass. It is how a real transmitter is driven.
//
// --allow-real-audio-device survives for a bench device that is neither a cable nor the
// armed transmitter (a loopback codec, a measurement input), and it warns every time. It is
// an escape hatch; ARMED DEVICE is an authorisation. Do not reach for the first where the
// second is what you mean.
//
// AN M710 IS NEVER A PERMITTED DEVICE. The M710 transceivers never transmit, so any output
// device whose name mentions one is refused by every route above, arming included. That is a
// NAME check and therefore a backstop, not a guarantee: it cannot see what a cable is
// actually wired to. The guarantee is the operator naming the device they mean.
//
// The audio layer repeats the decision on the device it actually resolves
// (AudioConfig::virtual_cable_output_only), because a device name is matched by prefix and a
// typed name is not the same thing as the device that opens.
// =============================================================================

namespace modem_app
{

inline constexpr std::string_view allow_real_audio_device_flag{"--allow-real-audio-device"};
inline constexpr std::string_view transmit_flag{"--transmit"};
inline constexpr std::string_view transmit_device_flag{"--transmit-device"};
inline constexpr std::string_view bench_cable_marker{"CABLE"};
inline constexpr std::string_view never_transmit_marker{"M710"};

// Exit status of a refused run. Distinct from the tools' usage (2) and not-linked (3) codes.
inline constexpr int bench_refusal_exit_code = 4;

[[nodiscard]] constexpr bool is_bench_cable_device(std::string_view output_device) noexcept
{
    return output_device.find(bench_cable_marker) != std::string_view::npos;
}

[[nodiscard]] constexpr bool names_a_radio_that_never_transmits(std::string_view output_device) noexcept
{
    return output_device.find(never_transmit_marker) != std::string_view::npos;
}

// What the operator asked for, as far as transmitting is concerned. Gathered from the
// command line before anything is opened.
struct TransmitGate
{
    std::string_view output_device{};     // --output; empty means no output device was named
    std::string_view permitted_device{};  // --transmit-device
    bool armed{};                         // --transmit
    bool allow_real_device{};             // --allow-real-audio-device (bench escape hatch)

    // Whether "no output device" is a legitimate mode for THIS tool, which only the tool
    // knows. The station can listen, so for it an unnamed output means receive-only and is
    // always allowed. modem_ale_2g_tx_live exists to play a word and has no such mode, so an
    // unnamed output there is the SYSTEM DEFAULT OUTPUT - the least predictable destination
    // on the machine - and must be refused like any other unarmed real device.
    bool receive_only_allowed{};

    // Receive-only runs cannot transmit, so the tools must refuse to be ASKED to. A station
    // given --call with no --output would otherwise look like it was working while emitting
    // nothing, which teaches the operator the wrong thing about a tool whose job is to key a
    // transmitter.
    [[nodiscard]] constexpr bool can_transmit() const noexcept
    {
        return !(receive_only_allowed && output_device.empty());
    }

    // True only where the tool really is listening rather than defaulting to some device.
    [[nodiscard]] constexpr bool is_receive_only() const noexcept
    {
        return receive_only_allowed && output_device.empty();
    }
};

// Whether `flag` appears among argv[1..argc).
[[nodiscard]] inline bool has_flag(int argc, char** argv, std::string_view flag) noexcept
{
    for (int index = 1; index < argc; ++index)
    {
        if (std::string_view{argv[index]} == flag)
        {
            return true;
        }
    }

    return false;
}

// Removes every occurrence of `flag` from argv[1..argc), compacting the rest in place and lowering argc.
// Returns whether the flag was present.
[[nodiscard]] inline bool take_flag(int& argc, char** argv, std::string_view flag) noexcept
{
    bool found = false;
    int kept = 1;

    for (int index = 1; index < argc; ++index)
    {
        if (std::string_view{argv[index]} == flag)
        {
            found = true;
        }
        else
        {
            argv[kept] = argv[index];
            ++kept;
        }
    }

    argc = kept;
    return found;
}

// Removes `flag` and the value following it from argv[1..argc), compacting the rest in place
// and lowering argc, and returns that value (empty when the flag is absent). For tools whose
// other arguments are positional, so a flag with a value has to leave the positions intact.
// A trailing `flag` with no value after it is removed and returns empty, which the gate then
// refuses - the same answer as --transmit-device with no name.
[[nodiscard]] inline std::string_view take_option(int& argc, char** argv, std::string_view flag) noexcept
{
    std::string_view value{};
    int kept = 1;

    for (int index = 1; index < argc; ++index)
    {
        if (std::string_view{argv[index]} == flag)
        {
            if ((index + 1) < argc)
            {
                value = std::string_view{argv[index + 1]};
                ++index; // and skip the value
            }
        }
        else
        {
            argv[kept] = argv[index];
            ++kept;
        }
    }

    argc = kept;
    return value;
}

inline void print_output_refusal(std::string_view tool, const TransmitGate& gate, std::string_view reason) noexcept
{
    const std::string_view device = gate.output_device;
    const char* device_text = device.empty() ? "" : device.data(); // an empty view may carry a null pointer
    std::fprintf(stderr,
                 "\n"
                 "################################################################################\n"
                 "# REFUSED: %.*s will not open this output device.\n"
                 "#\n"
                 "#   output device: \"%.*s\"%s\n"
                 "#   reason:        %.*s\n"
                 "#\n"
                 "#   Nothing was opened and nothing was played.\n"
                 "#\n"
                 "#   This tool has no PTT and no CAT: a radio transmits only if its VOX hears this\n"
                 "#   audio. So it will drive only\n"
                 "#     - the VB-Audio virtual cable (an output device whose name contains \"CABLE\"), or\n"
                 "#     - the one device named by %.*s <name>, with %.*s given\n"
                 "#       and --output set to exactly that name.\n"
                 "#\n"
                 "#   An M710 is never a permitted device; the M710 transceivers never transmit.\n"
                 "#\n"
                 "#   For a bench device that is neither, %.*s warns and proceeds.\n"
                 "#   Use it only if you are certain that device cannot reach a radio on the air.\n"
                 "################################################################################\n",
                 static_cast<int>(tool.size()), tool.data(),
                 static_cast<int>(device.size()), device_text,
                 device.empty() ? "  (empty: the system default output)" : "",
                 static_cast<int>(reason.size()), reason.data(),
                 static_cast<int>(transmit_device_flag.size()), transmit_device_flag.data(),
                 static_cast<int>(transmit_flag.size()), transmit_flag.data(),
                 static_cast<int>(allow_real_audio_device_flag.size()), allow_real_audio_device_flag.data());
}

// True when the tool may open this output device. A refusal has already been printed when
// this returns false; the caller exits with bench_refusal_exit_code without opening anything.
[[nodiscard]] inline bool output_device_permitted(std::string_view tool, const TransmitGate& gate) noexcept
{
    // An M710 first, so no later route can let one through.
    if (names_a_radio_that_never_transmits(gate.output_device))
    {
        print_output_refusal(tool, gate, "the M710 transceivers never transmit");
        return false;
    }

    // RECEIVE-ONLY: nothing to play, nothing to guard. Only for a tool that can listen -
    // for one that always transmits, an unnamed output is the system default output and
    // falls through to the refusals below.
    if (gate.is_receive_only())
    {
        return true;
    }

    // BENCH CABLE: reaches no antenna.
    if (is_bench_cable_device(gate.output_device))
    {
        return true;
    }

    // ARMED DEVICE: the one device the operator named and armed.
    if (gate.armed)
    {
        if (gate.permitted_device.empty())
        {
            print_output_refusal(tool, gate, "--transmit needs --transmit-device <exact name>");
            return false;
        }

        if (gate.permitted_device != gate.output_device)
        {
            print_output_refusal(tool, gate, "--output is not the armed --transmit-device");
            return false;
        }

        std::fprintf(stderr, "TRANSMIT ARMED: %.*s will key \"%.*s\" and no other device.\n",
                     static_cast<int>(tool.size()), tool.data(),
                     static_cast<int>(gate.output_device.size()), gate.output_device.data());
        return true;
    }

    if (gate.permitted_device.empty() && !gate.allow_real_device)
    {
        print_output_refusal(tool, gate, "a real output device needs --transmit and --transmit-device");
        return false;
    }

    if (!gate.allow_real_device)
    {
        print_output_refusal(tool, gate, "--transmit-device was given without --transmit");
        return false;
    }

    std::fprintf(stderr, "WARNING: %.*s: %.*s given; the output is neither a virtual cable nor an armed device. Bench only.\n",
                 static_cast<int>(tool.size()), tool.data(),
                 static_cast<int>(allow_real_audio_device_flag.size()), allow_real_audio_device_flag.data());
    return true;
}

} // namespace modem_app

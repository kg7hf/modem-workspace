// SPDX-License-Identifier: GPL-3.0-or-later
// SPDX-FileCopyrightText: 2026 Paul R. Decker

// =============================================================================
// json_text - the one JSON string escape the campaign tools' writers need, so a record
// with a quote, a backslash or a control character in a free-text field still parses.
// =============================================================================
#pragma once

#include <cstdio>
#include <string>
#include <string_view>

namespace campaign_tools
{

// The text as the contents of a JSON string literal, without the surrounding quotes.
[[nodiscard]] inline std::string json_escape(std::string_view text)
{
    std::string out;
    out.reserve(text.size() + 8U);
    for (const char character : text)
    {
        switch (character)
        {
        case '"':
            out += "\\\"";
            break;
        case '\\':
            out += "\\\\";
            break;
        case '\n':
            out += "\\n";
            break;
        case '\r':
            out += "\\r";
            break;
        case '\t':
            out += "\\t";
            break;
        default:
            if (static_cast<unsigned char>(character) < 0x20U)
            {
                char escaped[8];
                std::snprintf(escaped, sizeof escaped, "\\u%04x", static_cast<unsigned>(static_cast<unsigned char>(character)));
                out += escaped;
            }
            else
            {
                out += character;
            }
            break;
        }
    }
    return out;
}

} // namespace campaign_tools

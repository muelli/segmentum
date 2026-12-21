/**
import { FileTypes } from './FileTypes';
 * Copyright (C) 2020 Hari Saksena <antiquete@proton.me>
 *
 * This file is part of StreamDL.
 *
 * SPDX-License-Identifier: GPL-3.0-or-later
 * (unmodified upstream file; Segmentum as a whole is distributed under
 * AGPL-3.0-or-later, see COPYING)
 *
 * StreamDL is free software: you can redistribute it and/or modify
 * it under the terms of the GNU General Public License as published by
 * the Free Software Foundation, either version 3 of the License, or
 * (at your option) any later version.
 *
 * StreamDL is distributed in the hope that it will be useful,
 * but WITHOUT ANY WARRANTY; without even the implied warranty of
 * MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
 * GNU General Public License for more details.
 *
 * You should have received a copy of the GNU General Public License
 * along with StreamDL.  If not, see <http://www.gnu.org/licenses/>.
 *
 * @format
 */

export enum FileTypes {
  ENC1_SOURCE = "ENC1_SOURCE",
  ENC1_REF = "ENC1_REF",
  VIDEO_FILE = "VIDEO_FILE",
  VIDEO_M3U8_REMOTE = "VIDEO_M3U8_REMOTE",
  VIDEO_M3U8_INLINE = "VIDEO_M3U8_INLINE",
  VIDEO_DASH_XML = "VIDEO_DASH_XML",
  VIDEO_DASH_JSON = "VIDEO_DASH_JSON",
  AUDIO_FILE = "AUDIO_FILE",
  /** Endless HTTP audio (web radio): recorded until the user stops it. */
  AUDIO_LIVE = "AUDIO_LIVE",
  SUB_VTT = "SUB_VTT",
  SUB_SRT = "SUB_SRT",
  SUB_TTML = "SUB_TTML"
};
#
# Copyright (C) 2018-2024 The LineageOS Project
#
# SPDX-License-Identifier: Apache-2.0
#

DEVICE_PATH := device/lge/joan

TARGET_OTA_ASSERT_DEVICE := v30,joan,h930,h932

# inherit from common repository
include device/lge/joan-common/BoardConfigCommon.mk

# Bootanimation (Vmax, 1440x512, built from bootanimation/vmax_bootanim.blend)
TARGET_BOOTANIMATION := $(DEVICE_PATH)/bootanimation/bootanimation.zip

# Kernel
TARGET_KERNEL_CONFIG := lineageos_joan_defconfig
ifeq ($(VMAX_LEAN),true)
TARGET_KERNEL_CONFIG += vmax_lean.config
endif

# Releasetools
TARGET_RELEASETOOLS_EXTENSIONS := $(DEVICE_PATH)/releasetools

# inherit from the proprietary version
include vendor/lge/joan/BoardConfigVendor.mk

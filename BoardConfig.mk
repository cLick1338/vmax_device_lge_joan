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
# Pin the kernel banner to its last commit, so unchanged kernels build identical images
TARGET_KERNEL_ADDITIONAL_FLAGS := KBUILD_BUILD_VERSION=1 KBUILD_BUILD_TIMESTAMP="$(shell TZ=UTC git -C kernel/lge/msm8998 log -1 --format=%cd --date=format-local:'%a %b %e %H:%M:%S UTC %Y')"
ifeq ($(VMAX_LEAN),true)
TARGET_KERNEL_CONFIG += vmax_lean.config
endif

# Releasetools
TARGET_RELEASETOOLS_EXTENSIONS := $(DEVICE_PATH)/releasetools

# inherit from the proprietary version
include vendor/lge/joan/BoardConfigVendor.mk
